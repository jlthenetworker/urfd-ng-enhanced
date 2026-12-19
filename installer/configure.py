#!/usr/bin/env python3
"""Phase 11C: generate private configuration files only; never install or start services."""
import argparse, ipaddress, json, os, re, secrets
from pathlib import Path
from urllib.parse import urlsplit

PORTS = {'DCS':30051,'DExtra':30001,'DPlus':20001,'DMRPlus':8880,'M17':17000,'URF':10017,'YSF':42000,'MMDVM':62030,'P25':41000,'NXDN':41400}

def letters(value):
    if not re.fullmatch('[A-Z]{1,26}', value) or len(set(value)) != len(value):
        raise ValueError('Modules must be unique uppercase A-Z letters')
    return ''.join(sorted(value))

def validate_admin_password(password):
    # Both the reflector and supervisor must read exactly the value typed here.
    # They strip INI comments (# or ;) and/or surrounding whitespace.
    if not re.fullmatch(r'[ -~]{15,128}', password) or password != password.strip() or '#' in password or ';' in password:
        raise ValueError('Use 15–128 printable ASCII characters, without #, ; or spaces at either end.')

def generate(callsign, url, modules='A', protocols=('M17',), bind='127.0.0.1', external=None, tc_modules='', tc_bind='127.0.0.1', tc_host='127.0.0.1', sessions=0, data_dir='/usr/local/etc/urfd-ng', p25_id=None, nxdn_id=None, *, mmdvm_default_module=None, mmdvm_require_auth=False, admin_password=None):
    if not re.fullmatch('URF[A-Z0-9]{3}', callsign): raise ValueError('Invalid reflector callsign')
    u=urlsplit(url)
    if not re.fullmatch(r'https?://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9._/-]*)?',url) or not u.hostname or u.username or u.password: raise ValueError('Invalid dashboard URL')
    configured_modules=modules
    modules=letters(modules)
    protocols=tuple(protocols)
    if not protocols or len(set(protocols))!=len(protocols) or not set(protocols)<=PORTS.keys(): raise ValueError('Invalid protocols')
    if 'MMDVM' in protocols:
        if mmdvm_default_module is None:
            mmdvm_default_module = 'D' if 'D' in modules else configured_modules[0]
        if mmdvm_default_module != 'none' and (len(mmdvm_default_module) != 1 or mmdvm_default_module not in modules):
            raise ValueError('MMDVM default module must be one of the enabled modules or none')
    elif mmdvm_default_module is not None or mmdvm_require_auth:
        raise ValueError('A hotspot default module or password policy requires MMDVM')
    bind=str(ipaddress.IPv4Address(bind)); tc_bind=str(ipaddress.IPv4Address(tc_bind))
    if external is None and not ipaddress.ip_address(bind).is_loopback: raise ValueError('Explicit external IPv4 required for non-loopback binding')
    external=str(ipaddress.IPv4Address(external or bind))
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+',data_dir) or '..' in Path(data_dir).parts: raise ValueError('Invalid target data path')
    if tc_modules:
        tc_modules=letters(tc_modules)
        if not set(tc_modules)<=set(modules) or not 1<=sessions<=len(tc_modules): raise ValueError('Invalid transcoder module/session policy')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}',tc_host): raise ValueError('Invalid transcoder host')
    elif sessions: raise ValueError('No transcoder configured')
    for name, value, maximum in [('P25',p25_id,16777215),('NXDN',nxdn_id,65535)]:
        if name in protocols and (type(value) is not int or not 1<=value<=maximum): raise ValueError(name+' requires an operator-supplied reflector ID')
    if admin_password is None:
        admin_password = secrets.token_hex(24)
    else:
        validate_admin_password(admin_password)
    tc_secret=secrets.token_hex(24) if tc_modules else None
    sections={'Names':{'Callsign':callsign,'DashboardUrl':url},'DHT':{'Enable':'false'},'CallingHome':{'Enable':'false'},'IP Addresses':{'IPv4Binding':bind,'IPv4External':external,'IPCheckInterval':0},'Modules':{'Modules':modules},'Transcoder':{'Port':10100 if tc_modules else 0,'BindingAddress':tc_bind},'Echo':{'Enable':'false'}}
    if tc_modules: sections['Transcoder'].update(Modules=tc_modules,Password=tc_secret)
    for m in modules: sections['Modules'].update({'Description'+m:'Module '+m,'Protocols'+m:','.join(protocols)})
    for name,port in PORTS.items(): sections[name]={'Enable':str(name in protocols).lower(),'Port':port}
    sections['MMDVM'].update(RequireAuth=str(mmdvm_require_auth or 'MMDVM' not in protocols).lower(),DynamicTimeout=5)
    if 'D' in modules:
        for name in ('YSF', 'P25', 'NXDN'):
            sections[name]['AutoLinkModule'] = 'D'
        if 'MMDVM' not in protocols:
            sections['MMDVM']['AutoLinkModule'] = 'D'
    if mmdvm_default_module is not None and mmdvm_default_module != 'none':
        sections['MMDVM']['AutoLinkModule'] = mmdvm_default_module
    sections['YSF'].update(DefaultRxFreq=439000000,DefaultTxFreq=439000000,EnableDGID='true')
    if p25_id is not None: sections['P25']['ReflectorID']=p25_id
    if nxdn_id is not None: sections['NXDN']['ReflectorID']=nxdn_id
    for name in ('XLXPeer','G3','USRP','SVXServer','SvxReflector','OpenBridge','MMDVMClient','DCSClient','DExtraClient','DPlusClient','YSFClient'): sections[name]={'Enable':'false'}
    sections['XLXPeer']['Port']='10002'
    sections.update(Admin={'Enable':'true','Port':10101,'BindingAddress':'127.0.0.1','User':'admin','Password':admin_password},WebSocket={'Enable':'true','Port':10102,'BindingAddress':'127.0.0.1'},Dashboard={'Admin':'true','LinksIP':'HideIP','PeersIP':'HideIP'},Credentials={'Backend':'ini'})
    files={'PidPath':'urfd.pid','WhitelistPath':'urfd.whitelist','BlacklistPath':'urfd.blacklist','InterlinkPath':'urfd.interlink','G3TerminalPath':'urfd.terminal'}
    sections['Files']={k:data_dir+'/'+v for k,v in files.items()}
    out={v:'' for k,v in files.items() if k!='PidPath'}
    for section,file in [('DMR ID DB','dmrid.dat'),('NXDN ID DB','nxdn.dat'),('YSF TX/RX DB','ysfnode.dat')]:
        sections[section]={'Mode':'file','FilePath':data_dir+'/'+file}; out[file]=''
    if 'MMDVM' in protocols or 'DMRPlus' in protocols:
        # The reflector fetches and caches the directory; keep local entries usable.
        sections['DMR ID DB'].update(Mode='both', URL='https://radioid.net/static/user.csv', RefreshMin=1440)
    if 'NXDN' in protocols:
        # NXDN voice from IDs missing in this directory is dropped, so an empty file-only DB mutes all users.
        sections['NXDN ID DB'].update(Mode='both', URL='https://radioid.net/static/nxdn.csv', RefreshMin=1440)
    out['urfd.ini']='\n'.join('['+k+']\n'+'\n'.join(f'{a} = {b}' for a,b in v.items())+'\n' for k,v in sections.items())
    if tc_modules: out['tcd.ini']=f'ServerAddress = {tc_host}\nPort = 10100\nModules = {tc_modules}\nPassword = {tc_secret}\nMonitor = false\n'
    out['health-policy.json']=json.dumps({'required_transcoder_sessions':sessions,'required_bridge_names':[],'activation_allowed':False},indent=2)+'\n'
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('output',type=Path); p.add_argument('--callsign',required=True); p.add_argument('--url',required=True); p.add_argument('--modules',default='A'); p.add_argument('--protocols',default='M17'); p.add_argument('--bind',default='127.0.0.1'); p.add_argument('--external'); p.add_argument('--tc-modules',default=''); p.add_argument('--tc-bind',default='127.0.0.1'); p.add_argument('--tc-host',default='127.0.0.1'); p.add_argument('--sessions',type=int,default=0); p.add_argument('--data-dir',default='/usr/local/etc/urfd-ng'); p.add_argument('--p25-id',type=int); p.add_argument('--nxdn-id',type=int)
    p.add_argument('--mmdvm-default-module', help='enabled module or none (default: D if enabled, otherwise first entered module)')
    p.add_argument('--require-hotspot-passwords', dest='mmdvm_require_auth', action='store_true')
    kw=vars(p.parse_args()); output=kw.pop('output'); kw['protocols']=kw['protocols'].split(',')
    try: files=generate(**kw)
    except ValueError as e: p.error(str(e))
    os.umask(0o077); output.mkdir(mode=0o700,parents=False,exist_ok=False)
    for name,content in files.items():
        with (output/name).open('x') as f: f.write(content)
    print('Private configuration files created. Not installed; no services started. Credentials are stored in private INI files.')
if __name__=='__main__': main()
