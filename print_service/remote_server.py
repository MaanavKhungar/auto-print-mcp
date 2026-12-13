"""Loopback Streamable HTTP MCP for a Cloudflare Tunnel; requires OAuth."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
from pydantic import AnyHttpUrl
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.auth.routes import build_metadata
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull
from starlette.responses import JSONResponse
from starlette.routing import Route
from .factory import create_service
from .mcp_server import create_server
from .remote_auth import PrinterOAuth
from .remote_documents import RemoteDocuments
from .storage import default_data_dir
from .web_ui import ui_routes


class RequestLimit:
    """Bound every public request before SDK form/JSON parsing; files arrive by reference."""
    def __init__(self,app): self.app=app

    async def __call__(self,scope,receive,send):
        if scope['type'] != 'http':
            return await self.app(scope,receive,send)
        body=bytearray()
        while True:
            message=await receive()
            if message['type'] == 'http.disconnect': return
            body.extend(message.get('body',b''))
            if len(body)>65536:
                return await JSONResponse({'error':'request_too_large'},413)(scope,receive,send)
            if not message.get('more_body',False): break
        delivered=False
        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered=True
                return {'type':'http.request','body':bytes(body),'more_body':False}
            return await receive()
        await self.app(scope,bounded_receive,send)


def check_origin(origin):
    parsed=urlsplit(origin)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.path not in {'','/'} or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.port not in {None,443}:
        raise ValueError('Public URL must be an HTTPS origin, e.g. https://printer.example.com')
    return origin.rstrip('/')


def provider(directory,origin):
    settings=json.loads((directory/'remote-config.json').read_text())
    return PrinterOAuth(directory,check_origin(origin),settings['password_hash'])


def create_app(directory=None,origin=None,*,service=None,read_only=False):
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    directory=Path(directory or default_data_dir()).resolve()
    origin=check_origin(origin or os.environ.get('MCP_PRINTER_PUBLIC_URL',''))
    oauth=provider(directory,origin)
    service=service or create_service(directory)
    server=create_server(service,read_only=read_only,remote_documents=RemoteDocuments(service),
        auth_server_provider=oauth,
        auth=AuthSettings(issuer_url=origin,resource_server_url=oauth.resource,required_scopes=['printer'],
            validate_token_resource=True,client_registration_options=ClientRegistrationOptions(enabled=False),
            revocation_options=RevocationOptions(enabled=True)),
        host='127.0.0.1',stateless_http=True,json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[urlsplit(origin).netloc],allowed_origins=[origin]))
    app=server.streamable_http_app()
    metadata=build_metadata(AnyHttpUrl(origin),None,ClientRegistrationOptions(enabled=False,valid_scopes=['printer']),RevocationOptions(enabled=True)).model_dump(mode='json',exclude_none=True)
    metadata['token_endpoint_auth_methods_supported']=['none']
    async def discovery(request):
        return JSONResponse(metadata,headers={'Access-Control-Allow-Origin':'*','Cache-Control':'no-store'})
    app.routes[:]=[r for r in app.routes if getattr(r,'path','') not in {'/.well-known/oauth-authorization-server','/revoke'}]
    app.routes.insert(0,Route('/.well-known/oauth-authorization-server',discovery))
    app.routes.extend(oauth.routes())
    app.routes.extend(ui_routes(origin))
    return RequestLimit(app)


def main():
    parser=argparse.ArgumentParser(description='Configure and run authenticated remote printer MCP')
    parser.add_argument('--data-dir',default=str(default_data_dir()))
    sub=parser.add_subparsers(dest='action',required=True)
    sub.add_parser('init',help='Set/rotate the single account password; revokes existing grants')
    register=sub.add_parser('register-client',help='Register an exact HTTPS OAuth callback supplied by your client')
    register.add_argument('--client-id',required=True)
    register.add_argument('--redirect-uri',action='append',required=True)
    register.add_argument('--public-url',required=True)
    sub.add_parser('revoke-all',help='Revoke every connection while retaining registered clients')
    run=sub.add_parser('serve')
    run.add_argument('--public-url',default=os.environ.get('MCP_PRINTER_PUBLIC_URL'))
    run.add_argument('--port',type=int,default=8765)
    run.add_argument('--read-only',action='store_true')
    args=parser.parse_args()
    directory=Path(args.data_dir).expanduser().resolve()
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if args.action == 'init':
        password=getpass.getpass('New printer password (at least 16 characters): ')
        if len(password)<16 or password != getpass.getpass('Confirm password: '):
            parser.error('Passwords must match and have at least 16 characters.')
        salt=secrets.token_bytes(16)
        hashed=hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1).hex()
        path=directory/'remote-config.json'
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
        with os.fdopen(fd,'w') as stream: json.dump({'password_hash':salt.hex()+':'+hashed},stream)
        path.chmod(0o600)
        print('Password saved locally. Restart the HTTP service after rotation. Existing grants will be invalid.')
    elif args.action == 'register-client':
        oauth=provider(directory,args.public_url)
        for uri in args.redirect_uri:
            parsed=urlsplit(uri)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                parser.error('Callbacks must be exact HTTPS URLs without credentials or fragments.')
        client=OAuthClientInformationFull(client_id=args.client_id,redirect_uris=args.redirect_uri,token_endpoint_auth_method='none',scope='printer',client_name='MCP Printer')
        oauth.put('client:'+args.client_id,'client',client.model_dump(mode='json'),10*365*86400)
        print('Registered public PKCE client. Client secret: leave blank.')
    elif args.action == 'revoke-all':
        import sqlite3
        with sqlite3.connect(directory/'oauth.sqlite3') as db:
            db.execute("DELETE FROM grants WHERE kind != 'client'")
        print('All connections revoked.')
    else:
        import uvicorn
        uvicorn.run(create_app(directory,args.public_url,read_only=args.read_only),host='127.0.0.1',port=args.port,
                    proxy_headers=False,access_log=False)


if __name__ == '__main__': main()
