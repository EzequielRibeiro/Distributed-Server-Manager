"""Exercise the browser page cache without a live Controller."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("script_name", ["customer-instance-v2.js", "controller-instance-core.js"])
def test_page_cache_expiration_invalidation_and_singleflight(script_name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = Path(__file__).resolve().parents[1] / "dashboard/web" / script_name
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


@pytest.mark.parametrize("script_name", ["customer-instance-v2.js", "controller-instance-core.js"])
def test_range_controls_utc_and_legacy_notice(script_name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = Path(__file__).resolve().parents[1] / "dashboard/web" / script_name
    script = r"""
const fs=require("fs"),vm=require("vm"),assert=require("assert/strict");
const source=fs.readFileSync(process.argv[1],"utf8"),start=source.indexOf("function fileRangeFilters()"),end=source.indexOf("\n",start);
const values={},context=vm.createContext({$:id=>({value:values[id]??""})});
vm.runInContext(source.slice(start,end)+"\nthis.ranges=fileRangeFilters;",context);
assert.deepEqual(JSON.parse(JSON.stringify(context.ranges())),{});
values["file-date-from"]="2026-12-01";values["file-date-to"]="2026-12-01";values["file-size-min"]="0";values["file-size-max"]="2";
assert.deepEqual(JSON.parse(JSON.stringify(context.ranges())),{modified_from:Date.parse("2026-12-01T00:00:00Z")/1000,modified_before:Date.parse("2026-12-02T00:00:00Z")/1000,min_bytes:0,max_bytes:2097152});
values["file-size-min"]="3";assert.throws(context.ranges,/Intervalo/);
values["file-size-min"]="";values["file-date-from"]="2026-12-02";assert.throws(context.ranges,/Intervalo/);
assert.ok(source.includes("page.ranges_applied!==true"));
assert.ok(source.includes("datas e tamanhos não foram filtrados"));
"""
    subprocess.run([node, "-e", script, str(source)], check=True, timeout=20)



def test_file_manager_controls_present_in_both_surfaces():
    root = Path(__file__).resolve().parents[1] / "dashboard/web"
    controls = ("file-page-prev", "file-page-next", "file-page-label", "file-filter-form",
                "file-refresh", "file-date-from", "file-date-to", "file-size-min", "file-size-max")
    for name in ("customer-instance.html", "controller-instance.html"):
        html = (root / name).read_text(encoding="utf-8")
        for control in controls:
            assert html.count(f'id="{control}"') == 1, (name, control)
