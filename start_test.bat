@echo off
set MGSA_TEST_SQLITE=C:\Users\q_yoldoshov\AqilliKirishTurniketMG\local.sqlite
set MGSA_LOGIN_SECRET_FILE=C:\Users\q_yoldoshov\AqilliKirishTurniketMG\login_secret
set HIK_USER=admin
set HIK_PASSWORD=Admin123
set HIK_ENTRY_IP=10.10.50.158
set HIK_ENTRY_PORT=80

start "MGSA Web Server" cmd /k python -c "import ssl; from wsgiref.simple_server import make_server; from app import application; ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain('server.crt','server.key'); httpd=make_server('127.0.0.1',8443,application); httpd.socket=ctx.wrap_socket(httpd.socket,server_side=True); httpd.serve_forever()"

start "MGSA FR Listener" cmd /k python fr_listener.py