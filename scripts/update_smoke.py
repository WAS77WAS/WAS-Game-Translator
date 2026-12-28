"""Exercise replacement, real startup and failed health recovery with packaged Windows files."""
import hashlib,json,os,shutil,subprocess,tempfile
from pathlib import Path
from maintenance import apply
with tempfile.TemporaryDirectory() as tmp:
    base=Path('dist/WAS').resolve()
    target=Path(tmp)
    new=target/'new'
    new.mkdir()
    exe=base/'WAS.exe'
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    original=digest(exe)
    def startup():
        subprocess.run([str(exe),'--startup-check'],cwd=base,check=True,timeout=90)
    def plan():
        p=new/'WAS.exe'
        (target/'changes.json').write_text(json.dumps({'WAS.exe':dict(sha=digest(p),size=p.stat().st_size)}))
    (new/'WAS.exe').write_bytes(b'invalid fixture')
    plan()
    try:
        apply(base,target,startup)
    except OSError:
        pass
    else:
        raise AssertionError('Broken image accepted')
    assert digest(exe)==original
    startup()
    shutil.copy2(exe,new/'WAS.exe')
    plan()
    exe.write_bytes(b'damaged local fixture')
    apply(base,target,startup)
    assert digest(exe)==original
    print('PASS packaged executable rollback, repair and startup')
