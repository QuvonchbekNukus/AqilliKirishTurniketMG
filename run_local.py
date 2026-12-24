import ssl
from socketserver import ThreadingMixIn
from wsgiref.simple_server import make_server, WSGIServer
from config import load_env

load_env()

from app import application


class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


HOST = "127.0.0.1"
PORT = 8443

httpd = make_server(HOST, PORT, application, server_class=ThreadedWSGIServer)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile="server.crt", keyfile="server.key")
httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

print(f"Platforma ishga tushdi (multi-threaded): https://{HOST}:{PORT}")
httpd.serve_forever()