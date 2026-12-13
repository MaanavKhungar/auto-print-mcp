"""Bounded, volatile HTTP mailbox. OAuth and MCP execution stay on the Mac."""
import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
import hmac
import os
import secrets
import time
from urllib.parse import urlsplit
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from .remote_server import RequestLimit, check_origin
from .web_ui import ui_routes

REQUEST_HEADERS = {'authorization','cookie','content-type','accept','origin','mcp-protocol-version','mcp-session-id','last-event-id'}
RESPONSE_HEADERS = {'content-type','location','set-cookie','www-authenticate','cache-control','pragma','content-security-policy','referrer-policy','x-content-type-options','allow','retry-after','mcp-session-id','access-control-allow-origin','access-control-allow-methods','access-control-allow-headers'}
PUBLIC_PATHS = {'/mcp','/.well-known/oauth-authorization-server','/.well-known/oauth-protected-resource',
                '/.well-known/oauth-protected-resource/mcp','/authorize','/oauth/login','/token','/revoke'}


@dataclass
class Pending:
    envelope: dict
    future: asyncio.Future
    deadline: float
    lease: str | None = None


class Mailbox:
    def __init__(self, *, timeout=50, capacity=32, online_window=12):
        self.timeout, self.capacity, self.online_window = timeout, capacity, online_window
        self.pending = OrderedDict()
        self.last_poll = float('-inf')

    def online(self):
        return time.monotonic()-self.last_poll < self.online_window

    async def forward(self, envelope):
        if not self.online(): return None, 503
        if len(self.pending) >= self.capacity: return None, 429
        request_id=secrets.token_urlsafe(24)
        future=asyncio.get_running_loop().create_future()
        self.pending[request_id]=Pending({**envelope,'relay_id':request_id},future,time.monotonic()+self.timeout)
        try:
            return await asyncio.wait_for(future,self.timeout), 200
        except asyncio.TimeoutError:
            return None, 504
        finally:
            self.pending.pop(request_id,None)

    def poll(self):
        self.last_poll=time.monotonic()
        for pending in self.pending.values():
            if pending.lease is None and pending.deadline > time.monotonic() and not pending.future.done():
                pending.lease=secrets.token_urlsafe(24)
                return {**pending.envelope,'lease':pending.lease}
        return None

    def complete(self, value):
        pending=self.pending.get(value['relay_id'])
        if pending is None or pending.deadline <= time.monotonic(): return False
        if pending.lease is None or not hmac.compare_digest(pending.lease,value['lease']): return False
        if not pending.future.done(): pending.future.set_result(value)
        return True


def create_relay(worker_token, public_url, *, mailbox=None):
    if len(worker_token)<32: raise ValueError('Worker token must contain at least 32 characters.')
    origin=check_origin(public_url)
    mailbox=mailbox or Mailbox()

    def authorized(request):
        return hmac.compare_digest(request.headers.get('authorization','').encode('utf-8'), ('Bearer '+worker_token).encode('utf-8'))

    async def poll(request):
        if not authorized(request): return JSONResponse({'error':'unauthorized'},401)
        return JSONResponse({'request':mailbox.poll()},headers={'Cache-Control':'no-store'})

    async def results(request):
        if not authorized(request): return JSONResponse({'error':'unauthorized'},401)
        try:
            value=await request.json()
            if not isinstance(value,dict) or not isinstance(value.get('relay_id'),str) or not isinstance(value.get('lease'),str): raise ValueError()
            if type(value.get('status')) is not int or not 200 <= value['status'] <= 599: raise ValueError()
            body=base64.b64decode(value['body'],validate=True)
            if len(body)>32768: raise ValueError()
            headers=value['headers']
            if not isinstance(headers,list) or len(headers)>32: raise ValueError()
            for name,content in headers:
                if name.lower() not in RESPONSE_HEADERS or not isinstance(content,str) or '\r' in content or '\n' in content: raise ValueError()
            accepted=mailbox.complete(value)
        except (ValueError,TypeError,KeyError):
            return JSONResponse({'error':'invalid_result'},400)
        return JSONResponse({'accepted':accepted},status_code=200 if accepted else 410)

    async def public(request):
        if request.url.path not in PUBLIC_PATHS: return Response(status_code=404)
        if request.headers.get('host') != urlsplit(origin).netloc: return Response(status_code=421)
        # We expose stateless JSON responses; do not open persistent SSE streams.
        if request.url.path == '/mcp' and request.method != 'POST': return Response(status_code=405,headers={'Allow':'POST'})
        result,status=await mailbox.forward({'method':request.method,'path':request.url.path,
            'query':request.scope['query_string'].decode('ascii'),
            'headers':[(k,v) for k,v in request.headers.items() if k.lower() in REQUEST_HEADERS],
            'body':base64.b64encode(await request.body()).decode()})
        if result is None:
            return JSONResponse({'error':'relay_unavailable','message':'Mac unavailable or request interrupted. Check job status or retry with the SAME print request_id; the print may already have been accepted.'},status_code=status,headers={'Cache-Control':'no-store','Retry-After':'3'})
        response=Response(base64.b64decode(result['body']),status_code=result['status'])
        response.raw_headers=[(k.lower().encode('latin-1'),v.encode('latin-1')) for k,v in result['headers']]
        response.raw_headers.append((b'content-length',str(len(response.body)).encode()))
        return response

    async def health(request): return JSONResponse({'status':'ok'})
    app=Starlette(routes=[*ui_routes(origin),Route('/healthz',health),Route('/worker/poll',poll,methods=['POST']),
        Route('/worker/results',results,methods=['POST']),Route('/{path:path}',public,methods=['GET','POST','OPTIONS','DELETE'])])
    return RequestLimit(app)


def main():
    import uvicorn
    token=os.environ.get('MCP_WORKER_TOKEN','')
    origin=os.environ.get('MCP_PRINTER_PUBLIC_URL','')
    uvicorn.run(create_relay(token,origin),host='0.0.0.0',port=int(os.environ.get('PORT','8080')),
                workers=1,proxy_headers=False,access_log=False,log_level='warning')


if __name__ == '__main__': main()
