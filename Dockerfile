FROM python:3-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
ENV DEEPSEEK_API_KEY=""
ENV LISTEN_PORT=8080
ENV UPSTREAM=https://api.deepseek.com/v1
EXPOSE 8080
CMD ["python3", "-c", "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer;from urllib.request import Request,urlopen;from urllib.error import HTTPError;import os;U=os.environ.get('UPSTREAM','https://api.deepseek.com/v1').rstrip('/');K=os.environ.get('DEEPSEEK_API_KEY','');P=int(os.environ.get('LISTEN_PORT','8080'));class R(BaseHTTPRequestHandler):protocol_version='HTTP/1.1';def _f(self,m,p):url=U+p;b=self.rfile.read(int(self.headers.get('Content-Length')or 0));req=Request(url,data=b or None,method=m,headers={'Authorization':'Bearer '+K}if K else {});try:r=urlopen(req,timeout=120);except HTTPError as e:self.send_response(e.code);[self.send_header(k,v)for k,v in e.headers.items()];self.end_headers();self.wfile.write(e.read());return;self.send_response(r.status);[self.send_header(k,v)for k,v in r.headers.items()];self.end_headers();self.wfile.write(r.read());def do_GET(self):self._f('GET','/v1/models')if self.path=='/v1/models'else None;def do_POST(self):self._f('POST','/v1/chat/completions')if self.path=='/v1/chat/completions'else None;ThreadingHTTPServer(('0.0.0.0',P),R).serve_forever()"]
