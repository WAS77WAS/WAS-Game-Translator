"""Consent-driven, same-user differential repair of application files only."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from transfer import valid


def destination(base,key):
    parts=key.split("/")
    if (any(part in ("",".","..") or ":" in part or "\\" in part for part in parts)
            or parts[0] not in ("WAS.exe","Qwen-LICENSE.txt","engine","catalog","Notices","_internal")):
        raise ValueError("App file expected")
    path=base/key
    if path.resolve()!=base.resolve()/key:
        raise ValueError("Unexpected link")
    return path


def unpack(url,info,path,open_url=urllib.request.urlopen,progress=None,stop=None):
    """Retain compressed bytes until an entire verified ZIP member is available."""
    first=info["offset"]
    size=info["packed"]
    last=first+size-1
    if first<0 or size<=0 or info["size"]<0 or not re.fullmatch("[a-f0-9]{64}",info["sha"]):
        raise ValueError("Invalid entry")
    path.parent.mkdir(parents=True,exist_ok=True)
    part=path.with_name(path.name+"."+info["sha"][:16]+".partial")
    if part.is_symlink() or path.is_symlink():
        raise ValueError("Unexpected link")
    offset=part.stat().st_size if part.exists() else 0
    if offset>size:
        part.unlink()
        offset=0
    if offset<size:
        start=first+offset
        req=urllib.request.Request(url,headers={"Range":f"bytes={start}-{last}","Accept-Encoding":"identity"})
        with open_url(req,timeout=60) as stream:
            if stream.status!=206 or not stream.getheader("Content-Range","").startswith(f"bytes {start}-{last}/"):
                raise ValueError("Unexpected range")
            with part.open("ab") as out:
                while out.tell()<size:
                    if stop and stop.is_set():
                        raise InterruptedError()
                    block=stream.read(min(512*1024,size-out.tell()))
                    if not block or out.tell()+len(block)>size:
                        raise IOError("Incomplete range")
                    out.write(block)
                    if progress:
                        progress(out.tell(),len(block))
    decoder=zlib.decompressobj(-15)
    try:
        with path.open("wb") as out,part.open("rb") as source:
            while block:=source.read(512*1024):
                out.write(decoder.decompress(block,max(1,info["size"]-out.tell()+1)))
                if out.tell()>info["size"]:
                    raise ValueError("Oversized file")
            if not decoder.eof or decoder.unused_data:
                raise ValueError("Partial ZIP entry")
        if not valid(path,info["size"],info["sha"]):
            raise ValueError("Update checksum")
    except (ValueError,zlib.error) as exc:
        path.unlink(missing_ok=True)
        raise ValueError("Damaged update") from exc
    finally:
        part.unlink(missing_ok=True)


def stage(base,folder,tag,report,stop):
    from bootstrap import github,REPO
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-beta\.\d+)?",tag):
        raise ValueError("Release version")
    release=github(REPO+"/releases/tags/"+tag)
    assets={a["name"]:a for a in release["assets"]}
    asset=assets["WAS-Update.json"]
    url=f"https://github.com/{REPO}/releases/download/{tag}/"
    with urllib.request.urlopen(url+"WAS-Update.json",timeout=30) as stream:
        raw=stream.read(4*1024*1024)
    if asset.get("digest")!="sha256:"+hashlib.sha256(raw).hexdigest():
        raise ValueError("Unverified update index")
    index=json.loads(raw)
    if "v"+index["version"]!=tag or "WAS.exe" not in index["files"]:
        raise ValueError("Invalid release")
    changes={}
    target=folder/"maintenance"/tag
    for key,info in index["files"].items():
        if stop.is_set():
            raise InterruptedError()
        if not valid(destination(base,key),info["size"],info["sha"]):
            changes[key]=info
    if not changes:
        return ""
    total=sum(x["packed"] for x in changes.values())
    done=received=0
    started=time.monotonic()
    def tick(position,count):
        nonlocal received
        received+=count
        rate=received/max(.001,time.monotonic()-started)
        current=done+position
        phase=f"{current/1048576:.1f}/{total/1048576:.1f} MiB"
        if rate:
            phase+=f" · {rate/1024:.1f} KiB/s · ~{int((total-current)/rate)} s"
        report(phase,min(99,100*current//total))
    for key,info in changes.items():
        if stop.is_set():
            raise InterruptedError()
        path=destination(target/"new",key)
        if not valid(path,info["size"],info["sha"]):
            for attempt in range(3):
                try:
                    unpack(url+"WAS-Game-Translator-Portable.zip",info,path,progress=tick,stop=stop)
                    break
                except (OSError,ValueError):
                    if attempt==2 or stop.wait(2):
                        raise
        done+=info["packed"]
        tick(0,0)
    report("SHA-256 ✓",100)
    (target/"changes.json").write_text(json.dumps(changes),encoding="utf8")
    return str(target)


def apply(base,target,check):
    changes=json.loads((target/"changes.json").read_text(encoding="utf8"))
    saved=[]
    backup=target/("backup-"+str(time.time_ns()))
    try:
        for key,info in changes.items():
            src=destination(target/"new",key)
            dest=destination(base,key)
            if not valid(src,info["size"],info["sha"]):
                raise ValueError("Staged file changed")
            old=None
            if dest.exists():
                old=destination(backup,key)
                old.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(dest,old)
            dest.parent.mkdir(parents=True,exist_ok=True)
            temp=dest.with_name(dest.name+".was-new")
            shutil.copy2(src,temp)
            temp.replace(dest)
            saved.append((dest,old))
        check()
    except Exception:
        for dest,old in reversed(saved):
            if old:
                shutil.copy2(old,dest)
            else:
                dest.unlink(missing_ok=True)
        raise


def launch(base,target):
    # Run a copy so the installed executable and loaded Qt DLLs are replaceable.
    helper=Path(tempfile.mkdtemp(prefix="was-update-",dir=target))
    shutil.copytree(base/"_internal",helper/"_internal")
    exe=shutil.copy2(base/"WAS.exe",helper/"WAS.exe")
    with (target/"changes.json").open("rb") as stream:
        digest=hashlib.file_digest(stream,"sha256").hexdigest()
    subprocess.Popen([str(exe),"--apply-was",str(base),str(os.getpid()),digest],cwd=helper)


def complete():
    import ctypes
    base=Path(sys.argv[2]).resolve()
    target=Path(sys.executable).resolve().parent.parent
    if not (base/"WAS.exe").exists() or not (base/"catalog").is_dir():
        return 2
    kernel=ctypes.windll.kernel32
    kernel.OpenProcess.restype=ctypes.c_void_p
    handle=kernel.OpenProcess(0x100000,False,int(sys.argv[3]))
    if handle:
        if kernel.WaitForSingleObject(ctypes.c_void_p(handle),60000)!=0:
            return 3
        kernel.CloseHandle(ctypes.c_void_p(handle))
    def check():
        subprocess.run([str(base/"WAS.exe"),"--startup-check"],timeout=60,check=True,cwd=base)
    try:
        with (target/"changes.json").open("rb") as stream:
            if hashlib.file_digest(stream,"sha256").hexdigest()!=sys.argv[4]:
                raise ValueError("Changed update plan")
        apply(base,target,check)
    except Exception:
        ctypes.windll.user32.MessageBoxW(None,"تعذّر تطبيق التحديث. تحقق من النسخة السابقة.","WAS",16)
    subprocess.Popen([str(base/"WAS.exe")],cwd=base)
    return 0
