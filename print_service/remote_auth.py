"""Single-account OAuth: SDK validates redirect URIs, PKCE and client authentication."""
from contextlib import closing
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from urllib.parse import urlencode
from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken, AuthorizeError, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import Response
from starlette.routing import Route
from .web_ui import login_page, message_page


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PrinterOAuth:
    def __init__(self, directory, origin, password_hash):
        self.origin = origin
        self.resource = origin + '/mcp'
        self.password_hash = password_hash
        self.db_path = directory / 'oauth.sqlite3'
        with closing(self.db()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS grants (key TEXT PRIMARY KEY, kind TEXT, payload TEXT, expires REAL)')
        self.db_path.chmod(0o600)

    def db(self):
        return sqlite3.connect(self.db_path, timeout=30)

    def put(self, value, kind, data, seconds, db=None):
        if db is None:
            with closing(self.db()) as conn, conn:
                self.put(value, kind, data, seconds, conn)
            return
        db.execute('INSERT OR REPLACE INTO grants VALUES (?,?,?,?)',
                   (digest(value), kind, json.dumps(data), time.time()+seconds))

    def read(self, value, kind, db=None):
        if db is None:
            with closing(self.db()) as conn, conn:
                return self.read(value, kind, conn)
        row = db.execute('SELECT payload,expires FROM grants WHERE key=? AND kind=?', (digest(value),kind)).fetchone()
        return json.loads(row[0]) if row and row[1] > time.time() else None

    def valid(self, data, db=None):
        return bool(data and data.get('resource') == self.resource and
                    data.get('credential') == self.password_hash and self.read(data['family'], 'family', db) is not None)

    async def get_client(self, client_id):
        value = self.read('client:'+client_id, 'client')
        return OAuthClientInformationFull.model_validate(value) if value else None

    async def register_client(self, client_info):
        raise NotImplementedError('Register exact client callbacks using the local CLI.')

    async def authorize(self, client, params):
        import re
        if params.resource != self.resource:
            raise AuthorizeError('invalid_target', 'Use the advertised printer resource.')
        if params.scopes != ['printer'] or not re.fullmatch(r'[A-Za-z0-9_-]{43}', params.code_challenge):
            raise AuthorizeError('invalid_request', 'The printer scope and S256 PKCE are required.')
        with closing(self.db()) as db, db:
            db.execute('DELETE FROM grants WHERE expires <= ?', (time.time(),))
            if db.execute("SELECT COUNT(*) FROM grants WHERE kind='pending'").fetchone()[0] >= 1000:
                raise AuthorizeError('temporarily_unavailable','Too many pending sign-ins. Try later.')
        pending = secrets.token_urlsafe(32)
        self.put(pending, 'pending', {'client_id':client.client_id, **params.model_dump(mode='json')}, 600)
        return self.origin + '/oauth/login?' + urlencode({'request':pending})

    async def login(self, request):
        pending = request.query_params.get('request','')
        data = self.read(pending,'pending')
        if not data:
            return message_page('Connection expired', 'Return to your AI client and start a new connection. This sign-in link has expired or was already used.')
        error=''
        status=200
        cookie = '__Host-printer-oauth'
        if request.method == 'POST':
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body)>4096:
                    return message_page('Unable to sign in', 'The sign-in request was too large. Return to your client and connect again.',status=413)
            from urllib.parse import parse_qs
            form = parse_qs(body.decode('utf-8', errors='replace'))
            nonce = request.cookies.get(cookie,'')
            if request.headers.get('origin') != self.origin or not nonce or not hmac.compare_digest(nonce.encode(),form.get('csrf',[''])[0].encode()) or self.read('csrf:'+nonce,'csrf') != {'request':pending}:
                return message_page('Please reconnect', 'This sign-in page is no longer valid. Return to your AI client and start a new connection.',status=403)
            # Globally shared persisted limit; spoofed proxy IP headers cannot bypass it.
            with closing(self.db()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                attempts = self.read('attempts','attempts',db) or {'count':0}
                attempts['count'] += 1
                self.put('attempts','attempts',attempts,60,db)
            if attempts['count'] > 10:
                return message_page('Try again shortly', 'Too many sign-in attempts. Wait one minute, then return to your AI client and connect again.',status=429)
            salt, expected = self.password_hash.split(':')
            actual = hashlib.scrypt(form.get('password',[''])[0].encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()
            if not hmac.compare_digest(actual,expected):
                error='Incorrect printer password. Check it and try again.'
                status=403
            else:
                code, family = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                with closing(self.db()) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    if not self.read(pending,'pending',db):
                        return message_page('Connection expired', 'This sign-in link was already used. Return to your AI client and start a new connection.')
                    db.execute('DELETE FROM grants WHERE key IN (?,?)',(digest(pending),digest('csrf:'+nonce)))
                    self.put(family,'family',{},30*86400,db)
                    self.put(code,'code',{**data,'family':family,'credential':self.password_hash},120,db)
                target=data['redirect_uri']
                target += ('&' if '?' in target else '?') + urlencode({'code':code, **({'state':data['state']} if data.get('state') is not None else {})})
                # Complete the POST before navigating: form-action may block HTTP redirect chains.
                response=message_page('You’re signed in', 'Returning to your AI client. If nothing happens, use the button below.',
                                      status=200,target=target,nonce=secrets.token_urlsafe(24))
                response.delete_cookie(cookie,secure=True,httponly=True,samesite='lax')
                return response
        nonce=secrets.token_urlsafe(32)
        self.put('csrf:'+nonce,'csrf',{'request':pending},600)
        response=login_page(data['client_id'],nonce,error=error,status=status)
        response.set_cookie(cookie,nonce,max_age=600,secure=True,httponly=True,samesite='lax',path='/')
        return response

    async def load_authorization_code(self, client, authorization_code):
        data=self.read(authorization_code,'code')
        if not self.valid(data) or data['client_id'] != client.client_id: return None
        return AuthorizationCode(code=authorization_code,client_id=client.client_id,scopes=data['scopes'],expires_at=time.time()+120,code_challenge=data['code_challenge'],redirect_uri=data['redirect_uri'],redirect_uri_provided_explicitly=data['redirect_uri_provided_explicitly'],resource=self.resource)

    def exchange(self,value,kind,client,scopes=None):
        with closing(self.db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            data=self.read(value,kind,db)
            if not self.valid(data,db) or data['client_id'] != client.client_id:
                raise TokenError('invalid_grant','Grant expired or revoked.')
            if data.get('used'):
                db.execute('DELETE FROM grants WHERE key=?',(digest(data['family']),))
                db.commit()
                raise TokenError('invalid_grant','Grant already used. Reconnect.')
            self.put(value,kind,{**data,'used':True},30*86400,db)
            fresh={k:v for k,v in data.items() if k != 'used'}
            if scopes is not None: fresh['scopes']=scopes
            access,refresh=secrets.token_urlsafe(32),secrets.token_urlsafe(32)
            self.put(access,'access',fresh,900,db)
            self.put(refresh,'refresh',fresh,30*86400,db)
        return OAuthToken(access_token=access,refresh_token=refresh,expires_in=900,scope=' '.join(fresh['scopes']))

    async def exchange_authorization_code(self,client,authorization_code):
        return self.exchange(authorization_code.code,'code',client)

    async def load_refresh_token(self,client,refresh_token):
        data=self.read(refresh_token,'refresh')
        if not self.valid(data) or data['client_id'] != client.client_id: return None
        return RefreshToken(token=refresh_token,client_id=client.client_id,scopes=data['scopes'],resource=self.resource)

    async def exchange_refresh_token(self,client,refresh_token,scopes):
        return self.exchange(refresh_token.token,'refresh',client,scopes)

    async def load_access_token(self,token):
        data=self.read(token,'access')
        if not self.valid(data): return None
        with closing(self.db()) as db, db:
            expiry=db.execute('SELECT expires FROM grants WHERE key=?',(digest(token),)).fetchone()[0]
        return AccessToken(token=token,client_id=data['client_id'],scopes=data['scopes'],expires_at=int(expiry),resource=self.resource)

    async def revoke_token(self,token):
        data=self.read(token.token,'access') or self.read(token.token,'refresh')
        if data:
            with closing(self.db()) as db, db:
                db.execute('DELETE FROM grants WHERE key=?',(digest(data['family']),))

    async def revoke(self, request):
        from mcp.server.auth.middleware.client_auth import ClientAuthenticator, AuthenticationError
        from starlette.responses import JSONResponse
        try:
            client = await ClientAuthenticator(self).authenticate_request(request)
        except AuthenticationError:
            return JSONResponse({'error':'invalid_client'},401)
        form = await request.form()
        value = form.get('token')
        if not isinstance(value,str) or len(value)>256:
            return JSONResponse({'error':'invalid_request'},400)
        token = await self.load_access_token(value) or await self.load_refresh_token(client,value)
        if token and token.client_id == client.client_id:
            await self.revoke_token(token)
        return Response(headers={'Cache-Control':'no-store'})

    def routes(self):
        return [Route('/oauth/login',self.login,methods=['GET','POST']), Route('/revoke',self.revoke,methods=['POST'])]
