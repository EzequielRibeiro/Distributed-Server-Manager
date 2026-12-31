#!/usr/bin/env python3
"""No real SteamCMD, account, or session files are required."""
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'core'))
from steam_session_probe_once import analyze, classify, check_once

class SteamSessionProbeOnceTest(unittest.TestCase):
 def test_classification_reason_codes_do_not_expose_output(self):
  examples=(
   ("Logging in user 'tester' to Steam Public...OK",0,'verified'),
   ('Logged in OK',0,'no_explicit_login_confirmation'),
   ("Logging in user 'tester' [U:1:123456] to Steam Public...OK",0,'verified'),
   ("Logging in user 'other' [U:1:123456] to Steam Public...OK",0,'account_mismatch'),
   ("Logging in user 'tester' [U:1:123456] to Steam Public...OK\nERROR! Login Failure",0,'authentication_rejected'),
   ("Logging in user 'tester' [U:1:invalid] to Steam Public...OK",0,'account_mismatch'),
   ("Logging in user 'anonymous' to Steam Public...OK\nLogged in OK",0,'account_mismatch'),
   ('Loading Steam API...OK\nWaiting for user info...OK',0,'no_explicit_login_confirmation'),
   ("Logging in user 'tester' to Steam Public...OK\nERROR! Login Failure",0,'authentication_rejected'),
   ("Logging in user 'tester' to Steam Public...OK",1,'steamcmd_nonzero_exit'),
   ('ERROR! Login Failure: Invalid Password PASSWORD=PRIVATE',0,'authentication_rejected'),
   ('No connection / failed to connect to Steam',0,'connection_failure'),
   ('ERROR! Unknown action',0,'steamcmd_reported_error'),
   ('some private SteamCMD output',6,'steamcmd_nonzero_exit'),
  )
  for output,code,expected in examples:
   with self.subTest(expected=expected,code=code):
    got=classify(output,code,'tester')
    self.assertEqual(got,expected)
    self.assertNotIn('PRIVATE',got)

 def test_fragmented_ack_requires_named_login_and_ordered_completion(self):
  header="Logging in user 'tester' [U:1:123456] to Steam Public..."
  config='Waiting for client config...OK'
  info='Waiting for user info...OK'
  for output,expected in (
   (header+'\r\n\x1b[32mOK\x1b[0m\r'+config+'\n'+info,'verified'),
   (header+'\nLogged in OK\n'+config+'\n'+info,'verified'),
   (header+'\nOK','no_explicit_login_confirmation'),
   (header+'\nOK\n'+info+'\n'+config,'no_explicit_login_confirmation'),
   (header+'\n'+config+'\n'+info,'no_explicit_login_confirmation'),
   (header+'\nLoading Steam API...OK\nOK\n'+config+'\n'+info,'no_explicit_login_confirmation'),
   (header+'\nOK\n'+config+'\n'+info+'\nSteam Guard confirmation required','authentication_rejected'),
   (header+'\nWaiting for confirmation...OK\n'+config+'\n'+info,'interactive_auth_required'),
   ("Logging in user 'other' to Steam Public...\nOK\n"+config+'\n'+info,'account_mismatch'),
   ("Connecting anonymously to Steam Public...OK\n"+header+'OK','account_mismatch'),
   (header+'OK\n'+header+'OK','ambiguous_login_attempts'),
   ("Logging in user 'other' to Steam Public\n"+header+'OK','ambiguous_login_attempts'),
   ("LogOnResponse [U:1:123456] result OK\nLogged in OK\n"+config+'\n'+info,'no_explicit_login_confirmation'),
   ('historical: '+header+'OK','no_explicit_login_confirmation'),
   (header+'OK unexpected text','no_explicit_login_confirmation'),
   (header+' \x1b[32mOK\x1b[0m','verified'),
   (header+'OK\nlogged in elsewhere','authentication_rejected'),
  ):
   with self.subTest(expected=expected):
    self.assertEqual(classify(output,0,'tester'),expected)

 def test_diagnostics_are_redacted_and_bound_to_invocation(self):
  evidence=analyze("Logging in user 'SECRET_ACCOUNT' [U:1:998877] to Steam Public...\n"
                   "OK\nWaiting for client config...OK\nWaiting for user info...OK\nPRIVATE_TOKEN",
                   0,'secret_account')
  self.assertEqual(evidence['result'],'verified')
  self.assertEqual(evidence['named_login_headers'],1)
  self.assertEqual(evidence['matching_login_headers'],1)
  self.assertEqual(evidence['login_ack'],'adjacent')
  self.assertTrue(evidence['client_config_ack'])
  self.assertTrue(evidence['user_info_ack_after_config'])
  for secret in ('SECRET_ACCOUNT','secret_account','998877','PRIVATE_TOKEN'):
   self.assertNotIn(secret,json.dumps(evidence))

 def test_shell_probe_uses_same_verifier_without_real_steam(self):
  with tempfile.TemporaryDirectory() as td:
   home=Path(td)
   binary=home/'steamcmd'
   count=home/'invocations'
   binary.write_text("#!/bin/sh\n"
                     "printf '%s\\n' call >> \"$HOME/invocations\"\n"
                     "test \"$#\" -eq 3 && test \"$1\" = +login && test \"$2\" = tester && test \"$3\" = +quit || exit 6\n"
                     "printf '%s\\n' \"$FAKE_OUTPUT\"\n")
   binary.chmod(0o700)
   cmd=['bash','-c','source "$1"; steam_auth_exec_as_runtime(){ shift 3; "$@"; }; '
        'steam_auth_probe_reusable_session "$(id -un)" "$2" "$2" "$3" tester "$4"',
        'test',str(ROOT/'core/steam_auth.sh'),str(home),str(binary),str(ROOT)]
   for output,expected in (
    ("Logging in user 'tester' to Steam Public...OK\nPRIVATE_TOKEN",0),
    ('Logged in OK\nPRIVATE_TOKEN',1),
    ("Logging in user 'other' to Steam Public...OK",1),
   ):
    proc=subprocess.run(cmd,env=dict(os.environ,FAKE_OUTPUT=output),capture_output=True,text=True)
    self.assertEqual(proc.returncode,expected,proc.stderr)
    self.assertEqual(json.loads(proc.stdout)['result']=='verified',expected==0)
    self.assertNotIn('PRIVATE_TOKEN',proc.stdout+proc.stderr)
   self.assertEqual(count.read_text().splitlines(),['call']*3)

 def test_default_is_plan_only(self):
  with tempfile.TemporaryDirectory() as td:
   p=subprocess.run([sys.executable,str(ROOT/'core/steam_session_probe_once.py'),'--home',td,'--steamcmd',str(Path(td)/'missing')],capture_output=True,text=True)
   self.assertEqual(p.returncode,0)
   self.assertIn('"will_run": false',p.stdout)
 def test_one_shot_suppresses_output_and_compares_metadata(self):
  with tempfile.TemporaryDirectory() as td:
   home=Path(td)
   file=home/'.local/share/Steam/config/config.vdf';file.parent.mkdir(parents=True)
   file.write_text('PRIVATE_STEAM_TOKEN')
   calls=[]
   def fake_runner(argv,**kw):
    calls.append((argv,kw))
    file.chmod(0o600)
    return subprocess.CompletedProcess(argv,0,"Logging in user 'tester' to Steam Public...OK\nPRIVATE_STEAM_TOKEN")
   r=check_once(home/'steamcmd',home,'tester',runner=fake_runner)
   self.assertEqual(r['result'],'verified')
   self.assertEqual(len(calls),1)
   self.assertEqual(calls[0][1]['env']['HOME'],str(home))
   self.assertNotIn('XDG_DATA_HOME',calls[0][1]['env'])
   self.assertEqual(r['session_metadata']['.local/share/Steam/config/config.vdf'],'changed')
   self.assertNotIn('PRIVATE_STEAM_TOKEN',str(r))
 def test_timeout_never_discloses_credentials(self):
  with tempfile.TemporaryDirectory() as td:
   def fake_runner(*a,**kw): raise subprocess.TimeoutExpired('private_binary',75,output='SECRET')
   r=check_once(Path(td)/'steamcmd',Path(td),'tester',runner=fake_runner)
   self.assertEqual(r['result'],'timeout')
   self.assertNotIn('SECRET',str(r))

if __name__=='__main__': unittest.main()
