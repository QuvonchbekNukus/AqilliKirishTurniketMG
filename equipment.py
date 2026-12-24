import ipaddress


PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
)


def endpoint(ip, port):
    address = ipaddress.IPv4Address(ip)
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError('Endpoint must be a private IPv4 address')
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError('Port must be between 1 and 65535')
    return str(address), port
