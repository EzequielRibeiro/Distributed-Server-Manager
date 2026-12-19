#!/usr/bin/env python3
"""Game-neutral upstream update detection for managed content."""
from __future__ import annotations
import json,os,re,stat,time,urllib.parse,urllib.request
from pathlib import Path
from typing import Any,Callable
_TOKEN=re.compile(r'^([0-9]+):([0-9]+)$')
_TIME_UPDATED=re.compile(r'"timeupdated"\s+"(\d+)"',re.I)
_CACHE:dict[str,tuple[float,str]]={}

def parse_workshop_package(value:Any)->tuple[str,str]:
 text=str(value or '').strip();match=_TOKEN.fullmatch(text)
 if not match:raise ValueError('invalid Steam Workshop package; expected AppID:PublishedFileId')
 return match.group(1),match.group(2)

def parse_workshop_manifest(text:str,item_id:str)->str|None:
 item=str(item_id or '').strip()
 if not item.isdigit():raise ValueError('invalid PublishedFileId')
 lines=str(text or '').splitlines();inside=False;depth=0;pending=False
 for raw in lines:
  s=raw.strip()
  if not inside and s==f'"{item}"':pending=True;continue
  if pending and not inside:
   if s=='{':inside=True;depth=1;pending=False
   elif s:pending=False
   continue
  if inside:
   depth+=s.count('{')-s.count('}')
   match=_TIME_UPDATED.search(s)
   if match:return match.group(1)
   if depth<=0:return None
 return None

def _manifest_candidates(state_root:Path,app_id:str)->list[Path]:
 name=f'appworkshop_{app_id}.acf';home=Path.home()
 # Match the Linux acquisition provider's persistent Steam HOME layouts.
 # Roots are local Agent configuration, never supplied by a content assignment.
 homes=[home,state_root]
 configured=os.environ.get('CAPIVARA_STEAM_HOME')
 if configured:homes.insert(0,Path(configured))
 roots=[state_root/'tools/steamcmd']
 for base in homes:
  roots.extend(base/sub for sub in ('Steam','Steam/steamcmd','.steam/steam','.steam/steamcmd','.local/share/Steam','.local/share/Steam/steamcmd'))
 return list(dict.fromkeys(root/'steamapps/workshop'/name for root in roots))

_MAX_MANIFEST_BYTES=16*1024*1024

def _read_workshop_manifest(path:Path)->str:
 # Open each component relative to a directory descriptor. Do not follow a
 # symlink, widen permissions, elevate privileges or read a special file.
 if not path.is_absolute() or '..' in path.parts:
  raise ValueError('invalid Workshop manifest path')
 dir_flags=os.O_PATH|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC
 fd=os.open('/',dir_flags)
 try:
  for component in path.parts[1:-1]:
   child=os.open(component,dir_flags,dir_fd=fd)
   os.close(fd);fd=child
  file_fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK,dir_fd=fd)
  try:
   before=os.fstat(file_fd)
   if not stat.S_ISREG(before.st_mode) or before.st_size>_MAX_MANIFEST_BYTES:
    raise ValueError('invalid Workshop manifest file')
   with os.fdopen(file_fd,'rb',closefd=False) as stream:
    data=stream.read(_MAX_MANIFEST_BYTES+1)
   after=os.fstat(file_fd)
   if len(data)>_MAX_MANIFEST_BYTES or len(data)!=after.st_size or (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):
    raise ValueError('Workshop manifest changed during read')
   return data.decode('utf-8',errors='replace')
  finally:os.close(file_fd)
 finally:os.close(fd)

def installed_workshop_revision(state_root:Path,package_id:str)->str|None:
 app_id,item_id=parse_workshop_package(package_id)
 revisions=set()
 for path in _manifest_candidates(state_root,app_id):
  try:value=parse_workshop_manifest(_read_workshop_manifest(path),item_id)
  except (OSError,ValueError):continue
  if value:revisions.add(value)
 # A second cache may contain a different revision. Do not guess precedence.
 return next(iter(revisions)) if len(revisions)==1 else None

def upstream_workshop_revision(package_id:str,*,ttl:int=300,opener:Callable[...,Any]=urllib.request.urlopen,force_refresh:bool=False)->str:
 _,item_id=parse_workshop_package(package_id);now=time.monotonic();cached=_CACHE.get(package_id)
 if cached and not force_refresh and now-cached[0]<ttl:return cached[1]
 data=urllib.parse.urlencode({'itemcount':'1','publishedfileids[0]':item_id}).encode('ascii')
 request=urllib.request.Request('https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/',data=data,headers={'User-Agent':'Capivara-Agent/1','Content-Type':'application/x-www-form-urlencoded'})
 with opener(request,timeout=30) as response:payload=json.loads(response.read().decode('utf-8'))
 details=((payload.get('response') or {}).get('publishedfiledetails') or [])
 revision=str((details[0] if details else {}).get('time_updated') or '').strip()
 if not revision.isdigit():raise RuntimeError('Steam Workshop revision metadata unavailable')
 _CACHE[package_id]=(now,revision);return revision

def detect_content_update(state:dict[str,Any],state_root:Path,*,opener=urllib.request.urlopen,force_refresh:bool=False)->dict[str,Any]:
 provider=str(state.get('provider') or '').strip().lower();ctype=str(state.get('content_type') or '').strip().lower();package=str(state.get('package_id') or '').strip()
 base={'schema_version':1,'provider':provider,'content_type':ctype,'package_id':package or None,'rollback_supported':True}
 if provider not in {'steam','steam-workshop'} or ctype!='workshop' or not package:return {**base,'detector_supported':False,'state':'unsupported','installed_revision':None,'available_revision':None}
 installed=installed_workshop_revision(state_root,package);available=upstream_workshop_revision(package,opener=opener,force_refresh=force_refresh)
 # The mutable Steam cache is not the instance's applied content. Only report
 # an installed revision when the independent local applied receipt agrees.
 if installed!=str(state.get('installed_version') or ''):installed=None
 status='unknown' if not installed else 'up_to_date' if installed==available else 'update_available'
 return {**base,'detector_supported':True,'state':status,'installed_revision':installed,'available_revision':available}

__all__=['detect_content_update','installed_workshop_revision','parse_workshop_manifest','parse_workshop_package','upstream_workshop_revision']
