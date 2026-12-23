import json,os,threading,sys,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
from workflow import *
class Server(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def valid(self):
        self.base='127.0.0.1:'+str(self.server.server_port)
        return self.headers.get('Host')==self.base
    def reply(self,obj,status=200,typ='application/json; charset=utf-8'):
        content=obj if isinstance(obj,bytes) else json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(content)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers();self.wfile.write(content)
    def do_GET(self):
        if not self.valid():return self.reply({},403)
        u=urlsplit(self.path)
        if u.path=='/api/state':
            with contextlib.closing(db(readonly=True)) as c:
                from urllib.parse import parse_qs
                try:t=batch(c,parse_qs(u.query).get('batch',[None])[0])
                except ValueError:return self.reply({},404)
                return self.reply(summary(c,t))
        files={'/':('index.html','text/html'),'/index.html':('index.html','text/html'),'/app.js':('app.js','text/javascript'),'/style.css':('style.css','text/css')}
        if u.path not in files:return self.reply({},404)
        f,typ=files[u.path];self.reply((BASE/'public'/f).read_bytes(),200,typ+'; charset=utf-8')
    def do_POST(self):
        if not self.valid() or self.headers.get('Origin')!='http://'+self.base or self.headers.get('X-Local-Action')!='1':return self.reply({},403)
        if self.path not in ('/api/pause','/api/resume'):return self.reply({},404)
        with contextlib.closing(db()) as c:
            bid=batch(c)['id']
            if (DATA/bid/'交付快照.json').exists():return self.reply({'error':'该批已归档'},409)
            if self.path.endswith('pause'):
                (DATA/'PAUSE').touch();msg='用户已暂停本机队列'
            else:
                why=halt(ignore_pause=True,batch_id=bid)
                if why:return self.reply(dict(error=why),409)
                (DATA/'PAUSE').unlink(missing_ok=True);msg='用户已解除暂停，续跑时先核对原记录'
            with tx(c):
                if self.path.endswith('pause'):dispatch.pause_active(c,bid)
                log(c,bid,msg)
                dispatch.signal(c,bid,'手动控制',msg,str(time.time_ns()))
        self.reply(dict(ok=True))
if __name__=='__main__':
    server=ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1]) if len(sys.argv)>1 else 18631),Server)
    print(f'http://127.0.0.1:{server.server_port}/',flush=True);server.serve_forever()
