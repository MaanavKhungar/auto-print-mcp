"""Outbound polling bridge into the existing local OAuth/MCP ASGI app."""
import argparse
import asyncio
import base64
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import httpx
from .cloud_relay import PUBLIC_PATHS, REQUEST_HEADERS, RESPONSE_HEADERS
from .remote_server import create_app, check_origin
from .storage import default_data_dir


class PollingWorker:
    def __init__(self, origin, token, app, *, interval=3, concurrency=8, transport=None):
        self.origin=check_origin(origin)
        if len(token)<32: raise ValueError('Invalid worker token.')
        self.token,self.app,self.interval,self.concurrency=token,app,interval,concurrency
        self.transport=transport
        self.stop=asyncio.Event()
        self.tasks=set()

    async def execute(self, envelope, local, cloud):
        try:
            path=envelope['path']
            if path not in PUBLIC_PATHS or (path == '/mcp' and envelope['method'] != 'POST'): raise ValueError()
            if envelope['method'] not in {'GET','POST','OPTIONS','DELETE'}: raise ValueError()
            body=base64.b64decode(envelope['body'],validate=True)
            if len(body)>65536: raise ValueError()
            headers=[(k,v) for k,v in envelope['headers'] if k.lower() in REQUEST_HEADERS]
            # Path is allowlisted; query cannot override authority. Never follow OAuth redirects.
            outgoing=local.build_request(envelope['method'],path+('?' + envelope['query'] if envelope['query'] else ''),headers=headers,content=body)
            # Each cloud request owns its cookies; never borrow the shared client's jar.
            outgoing.headers.pop('cookie',None)
            for name,value in headers:
                if name.lower() == 'cookie': outgoing.headers['cookie']=value
            response=await local.send(outgoing,follow_redirects=False)
            response_body=await response.aread()
            if len(response_body)>32768:
                response=httpx.Response(502,json={'error':'response_too_large'})
                response_body=response.content
            result={'relay_id':envelope['relay_id'],'lease':envelope['lease'],'status':response.status_code,
                'headers':[(k,v) for k,v in response.headers.multi_items() if k.lower() in RESPONSE_HEADERS],
                'body':base64.b64encode(response_body).decode()}
        except Exception:
            # Avoid signed URL, cookie, password or token disclosure in exception logs.
            result={'relay_id':envelope['relay_id'],'lease':envelope['lease'],'status':502,
                    'headers':[['content-type','application/json']],
                    'body':base64.b64encode(b'{"error":"local_request_failed"}').decode()}
        for attempt in range(3):
            try:
                sent=await cloud.post('/worker/results',json=result)
                if sent.status_code in {200,410}: return
                if sent.status_code in {401,403}: raise PermissionError('Worker authentication rejected.')
            except httpx.HTTPError: pass
            await asyncio.sleep(min(attempt+1,3))
        logging.warning('Relay result was not acknowledged; use the original print request_id to check/retry.')

    def finished(self,task):
        self.tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except PermissionError:
            logging.error('Worker authentication rejected; stopping worker.')
            self.stop.set()
        except Exception:
            logging.error('Local relay request failed; check job status before retrying.')

    async def run(self):
        logging.getLogger('httpx').setLevel(logging.WARNING)
        logging.getLogger('httpcore').setLevel(logging.WARNING)
        async with self.app.app.router.lifespan_context(self.app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url=self.origin,trust_env=False) as local:
                async with httpx.AsyncClient(base_url=self.origin,transport=self.transport,
                    headers={'Authorization':'Bearer '+self.token},timeout=15,follow_redirects=False,trust_env=False) as cloud:
                    failures=0
                    while not self.stop.is_set():
                        try:
                            if len(self.tasks)<self.concurrency:
                                response=await cloud.post('/worker/poll')
                                if response.status_code in {401,403}: raise PermissionError('Worker authentication rejected; update token.')
                                response.raise_for_status()
                                envelope=response.json()['request']
                                if envelope:
                                    task=asyncio.create_task(self.execute(envelope,local,cloud))
                                    self.tasks.add(task)
                                    task.add_done_callback(self.finished)
                                    # Fetch remaining requests immediately, up to the concurrency limit.
                                    continue
                            failures=0
                        except (httpx.HTTPError,ValueError,KeyError):
                            failures=min(failures+1,5)
                            logging.warning('Relay temporarily unreachable; reconnecting.')
                        try:
                            await asyncio.wait_for(self.stop.wait(),timeout=self.interval*max(1,failures))
                        except asyncio.TimeoutError: pass
                    if self.tasks:
                        await asyncio.gather(*self.tasks,return_exceptions=True)


def lock_worker(directory):
    file=(directory/'worker.lock').open('a')
    try:
        if os.name == 'nt':
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        file.close()
        raise RuntimeError('A worker already owns this data directory.') from None
    return file


def main():
    parser=argparse.ArgumentParser(description='Printer polling worker; no inbound network port required')
    parser.add_argument('--data-dir',default=str(default_data_dir()))
    sub=parser.add_subparsers(dest='action',required=True)
    sub.add_parser('init-token',help='Generate a private local worker token file (never prints it)')
    run=sub.add_parser('run')
    run.add_argument('--public-url',required=True)
    run.add_argument('--read-only',action='store_true')
    args=parser.parse_args()
    directory=Path(args.data_dir).expanduser().resolve()
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    token_file=directory/'worker-token'
    if args.action == 'init-token':
        fd=os.open(token_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream: stream.write(secrets.token_urlsafe(48))
        print('Created private data/worker-token. Upload this file to Secret Manager; do not paste its contents into chat.')
        return
    lock=lock_worker(directory)
    token=token_file.read_text().strip()
    app=create_app(directory,args.public_url,read_only=args.read_only)
    worker=PollingWorker(args.public_url,token,app)
    async def serve():
        loop=asyncio.get_running_loop()
        if os.name != 'nt':
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig,worker.stop.set)
        await worker.run()
    try: asyncio.run(serve())
    finally: lock.close()


if __name__ == '__main__': main()
