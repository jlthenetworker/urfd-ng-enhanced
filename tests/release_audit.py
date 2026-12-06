"""Heuristic release audit. Reports paths and rule names, never matched values."""
import re
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
def git(*args):
    return subprocess.check_output(['git','-C',str(ROOT),*args])
RULES={
    'private key':rb'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----',
    'GitHub token':rb'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,})\b',
    'AWS access key':rb'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b',
    'JWT':rb'\beyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{16,}\b',
    'credential URL':rb'https?://[^\s/@:"<>]+:[^\s/@:"<>]+@[^\s/"<>]+',
}
PRIVATE_NAME=re.compile(r'(?:^|/)(?:private-install-preview|private-config|rollback|maintenance-backup-[^/]+)(?:/|$)|(?:\.ini(?:\..*)?|\.pem|\.key|\.p12|\.pfx|\.log|\.zip|\.tar\.gz)$|(?:^|/)(?:health-policy|health|install-manifest)\.json$',re.I)
REQUIRED=('LICENSE','source/LICENSE','source/tcd/LICENSE','licenses/LGPL-2.1.txt','source/tcd/imbe/README.md','source/tcd/codec2/kiss_fft.cpp','source/dashboard/fonts/SAIRA-OFL.txt','docs/THIRD-PARTY-NOTICES.md')
def inspect(data):
    return [name for name,pat in RULES.items() if re.search(pat,data)]
def main():
    if git('rev-parse','--is-shallow-repository').strip()!=b'false':
        raise SystemExit('Full checkout history required (fetch-depth: 0)')
    seen=set();issues=set()
    commits=git('rev-list','HEAD').decode().splitlines()
    for commit in commits:
        for entry in git('ls-tree','-r','-z',commit).split(b'\0'):
            if not entry:continue
            header,rawpath=entry.split(b'\t',1)
            mode,kind,oid=header.decode().split()
            path=rawpath.decode('utf-8','replace')
            if PRIVATE_NAME.search(path):issues.add((path,'private/runtime filename'))
            if mode=='120000' or kind!='blob':issues.add((path,'nonregular source entry'))
            if kind!='blob' or (oid,path) in seen:continue
            seen.add((oid,path))
            data=git('cat-file','blob',oid)
            for rule in inspect(data):issues.add((path,rule))
    files=set(git('ls-tree','-r','--name-only','HEAD').decode().splitlines())
    for required in REQUIRED:
        if required not in files:issues.add((required,'missing notice'))
    for path,rule in sorted(issues):print(f'REVIEW {path}: {rule}')
    print(f'Inspected {len(seen)} path/blob pairs in {len(commits)} commits; {len(issues)} review findings')
    if issues:return 1
    print('Heuristic scan passed; not proof of absence of secrets or licensing compliance.')
    return 0
if __name__=='__main__':sys.exit(main())
