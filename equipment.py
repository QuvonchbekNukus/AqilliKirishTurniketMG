"""Inventory metadata and explicitly authorized point-to-point TCP diagnostic.
No device APIs, credentials, event ingestion, camera streams, or physical controls.
"""
import ipaddress,os,re,socket,time
from pathlib import Path

ALLOWLIST=Path(os.environ.get('MGSA_DEVICE_ALLOWLIST','/etc/mg-smart-access/device_endpoints.conf'))
PRIVATE=tuple(ipaddress.ip_network(x) for x in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
def endpoint(ip,port):
    # Reject hostnames, IPv6, public/service addresses, port ranges and CIDRs.
    address=ipaddress.IPv4Address(ip)
    if not any(address in net for net in PRIVATE) or not isinstance(port,int) or isinstance(port,bool) or not 1<=port<=65535:
        raise ValueError('Endpoint must be a private IPv4 address and a single TCP port')
    return str(address),port

def allowed_endpoints():
    try:
        if ALLOWLIST.is_symlink():return frozenset()
        st=ALLOWLIST.stat()
        if st.st_uid!=0 or st.st_mode & 0o022 or st.st_size>16384:return frozenset()
        lines=ALLOWLIST.read_text(encoding='ascii').splitlines()
        entries=set()
        for line in lines:
            line=line.partition('#')[0].strip()
            if not line:continue
            if not re.fullmatch(r'[0-9.]+:[0-9]{1,5}',line):return frozenset()
            ip,port=line.split(':');entries.add(endpoint(ip,int(port)))
        return frozenset(entries)
    except (OSError,ValueError,UnicodeError):return frozenset()

def probe(ip,port,approved=None):
    addr=endpoint(ip,port)
    if approved is None:approved=allowed_endpoints()
    if addr not in approved:raise PermissionError('Endpoint not explicitly approved')
    start=time.monotonic()
    # TCP handshake only. Never send payload, credentials, or device commands.
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
            s.settimeout(1.5)
            s.connect(addr)
        return 'tcp_reachable',max(0,round((time.monotonic()-start)*1000))
    except (TimeoutError,ConnectionRefusedError,OSError):
        return 'tcp_unreachable',None
