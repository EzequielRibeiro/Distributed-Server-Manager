"""Exercise the browser page cache without a live Controller."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_page_cache_expiration_invalidation_and_singleflight():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = Path(__file__).resolve().parents[1] / "dashboard/web/customer-instance-v2.js"
    script = r"""
const fs=require("fs"),vm=require("vm"),assert=require("assert/strict");
const source=fs.readFileSync(process.argv[1],"utf8");
const start=source.indexOf("const pendingFileLists=new Map()");
const end=source.indexOf("\n",source.indexOf("pendingFileLists.set(listKey,promise);return promise",start));
const code=source.slice(start,end+2);
let now=1000,calls=0,allowed=true,fail=false,hold=null;
const context=vm.createContext({
 iid:"instance-test",filePath:".",api:"/test",can:()=>allowed,
 Date:{now:()=>now},invalidateFileUsage:()=>{},
 request:async()=>({command_id:++calls}),
 waitAgentCommandStatus:async()=>{if(hold)await hold;if(fail)throw Error("failed");return {result:{pagination:{version:1,snapshot:"abc"},entries:[]}}},
});
vm.runInContext(code+"\nthis.list=fileCommand;this.invalidate=invalidateFilePages;",context);
(async()=>{
 const args=["list",".",null,{list_version:1,offset:0}];
 await Promise.all([context.list(...args),context.list(...args)]);
 assert.equal(calls,1);
 await context.list(...args);assert.equal(calls,1);
 now+=15001;await context.list(...args);assert.equal(calls,2);
 await context.list("mkdir","folder");await context.list(...args);assert.equal(calls,4);
 fail=true;await assert.rejects(context.list("delete","folder"));fail=false;
 await context.list(...args);assert.equal(calls,6);
 allowed=false;await assert.rejects(context.list(...args));allowed=true;
 context.invalidate();
 let release;hold=new Promise(resolve=>release=resolve);
 const stale=context.list(...args);await Promise.resolve();context.invalidate();
 hold=null;release();await stale;
 await context.list(...args);assert.equal(calls,8);
 for(let offset=1;offset<=10;offset++)await context.list("list",".",null,{list_version:1,offset});
 assert.equal(vm.runInContext("filePageCache.size",context),8);
 console.log("cache behavior verified");
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    subprocess.run([node, "-e", script, str(source)], check=True, timeout=20)
