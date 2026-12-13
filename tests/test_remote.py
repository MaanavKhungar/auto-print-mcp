import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import unittest
from urllib.parse import urlencode, urlsplit, parse_qs
from unittest.mock import patch
import httpx
from pypdf import PdfWriter
from starlette.testclient import TestClient
from print_service.remote_server import create_app, check_origin
from print_service.remote_auth import PrinterOAuth
from print_service.remote_documents import RemoteDocuments
from print_service.service import PrintService
from print_service.storage import JobStore
from print_service.errors import PrintError
from mcp.shared.auth import OAuthClientInformationFull
from mcp_fixture import FakeAdapter


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.password='a-long-test-printer-password'
        salt=secrets.token_bytes(16)
        self.hashed=salt.hex()+':'+hashlib.scrypt(self.password.encode(),salt=salt,n=16384,r=8,p=1).hex()
        (self.root/'remote-config.json').write_text(json.dumps({'password_hash':self.hashed}))
        self.oauth=PrinterOAuth(self.root,'https://printer.example.com',self.hashed)
        self.client=OAuthClientInformationFull(client_id='test-client',redirect_uris=['https://client.example.com/callback'],token_endpoint_auth_method='none',scope='printer')
        self.oauth.put('client:test-client','client',self.client.model_dump(mode='json'),3600)
        self.service=PrintService(FakeAdapter(self.root),store=JobStore(self.root))
        self.app=create_app(self.root,'https://printer.example.com',service=self.service)

    def authorize(self,client,*,password=None,challenge=None):
        self.verifier=secrets.token_urlsafe(32)
        challenge=challenge or base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b'=').decode()
        params={'response_type':'code','client_id':'test-client','redirect_uri':'https://client.example.com/callback','scope':'printer','state':'state-test','resource':self.oauth.resource,'code_challenge':challenge,'code_challenge_method':'S256'}
        response=client.get('/authorize',params=params,follow_redirects=False)
        self.assertEqual(response.status_code,302,response.text)
        location=response.headers['location']
        page=client.get(location)
        self.assertEqual(page.status_code,200)
        csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
        response=client.post(location,data={'csrf':csrf,'password':password or self.password},headers={'Origin':self.oauth.origin},follow_redirects=False)
        return response

    def token(self,client,code,verifier=None):
        return client.post('/token',data={'grant_type':'authorization_code','code':code,'code_verifier':verifier or self.verifier,'client_id':'test-client','redirect_uri':'https://client.example.com/callback','resource':self.oauth.resource})

    def test_oauth_and_protected_http_mcp(self):
        with TestClient(self.app,base_url=self.oauth.origin) as client:
            denied=client.post('/mcp',json={})
            self.assertEqual(denied.status_code,401)
            self.assertIn('resource_metadata',denied.headers['www-authenticate'])
            metadata=client.get('/.well-known/oauth-protected-resource/mcp')
            self.assertEqual(metadata.status_code,200,metadata.text)
            self.assertEqual(metadata.json()['resource'],self.oauth.resource)
            self.assertEqual(client.get('/.well-known/oauth-authorization-server').json()['token_endpoint_auth_methods_supported'],['none'])
            response=self.authorize(client)
            self.assertEqual(response.status_code,200,response.text)
            nonce=re.search(r'<script nonce="([^"]+)"',response.text)[1]
            self.assertIn("script-src 'nonce-"+nonce+"'",response.headers['content-security-policy'])
            self.assertIn("form-action 'none'",response.headers['content-security-policy'])
            self.assertEqual(response.headers['referrer-policy'],'no-referrer')
            self.assertIn('Continue to your client',response.text)
            self.assertNotIn('<form',response.text)
            query=parse_qs(urlsplit(json.loads(re.search(r'window\.location\.replace\((.*?)\);',response.text)[1])).query)
            self.assertEqual(query['state'],['state-test'])
            code=query['code'][0]
            token=self.token(client,code)
            self.assertEqual(token.status_code,200,token.text)
            access=token.json()['access_token']
            refresh=token.json()['refresh_token']
            headers={'Authorization':'Bearer '+access,'Accept':'application/json, text/event-stream'}
            tools=client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}})
            self.assertEqual(tools.status_code,200,tools.text)
            descriptors=tools.json()['result']['tools']
            upload=next(t for t in descriptors if t['name']=='upload_pdf')
            self.assertEqual(upload['_meta']['openai/fileParams'],['file'])
            file_schema=upload['inputSchema']['$defs']['PDFFile']
            self.assertEqual(set(file_schema['required']),{'download_url','file_id'})
            for field in ['download_url','file_id','mime_type','file_name']:
                self.assertEqual(file_schema['properties'][field]['type'],'string')
            names={t['name'] for t in tools.json()['result']['tools']}
            self.assertIn('upload_pdf',names)
            self.assertIn('print_document',names)
            self.assertNotIn('print_pdf',names)
            listing=client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'list_printers','arguments':{}}})
            self.assertEqual(listing.status_code,200,listing.text)
            self.assertFalse(listing.json()['result'].get('isError',False))
            renewed=client.post('/token',data={'grant_type':'refresh_token','refresh_token':refresh,'client_id':'test-client','scope':'printer'})
            self.assertEqual(renewed.status_code,200,renewed.text)
            self.assertEqual(self.token(client,code).status_code,400)
            # Replaying an already exchanged code revokes the whole grant family.
            self.assertIsNone(asyncio.run(self.oauth.load_access_token(renewed.json()['access_token'])))
            self.assertFalse((self.root/'fake-submissions.log').exists())

    def test_remote_upload_print_replay_and_revocation(self):
        pdf=self.root/'source.pdf'
        writer=PdfWriter(); writer.add_blank_page(width=100,height=100);writer.write(pdf)
        real_client=httpx.AsyncClient
        def factory(**kwargs):
            return real_client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=pdf.read_bytes())),**kwargs)
        with TestClient(self.app,base_url=self.oauth.origin) as client:
            response=self.authorize(client)
            code=parse_qs(urlsplit(json.loads(re.search(r'window\.location\.replace\((.*?)\);',response.text)[1])).query)['code'][0]
            token=self.token(client,code).json()
            headers={'Authorization':'Bearer '+token['access_token'],'Accept':'application/json, text/event-stream'}
            def call(name,arguments):
                response=client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}})
                self.assertEqual(response.status_code,200,response.text)
                return response.json()['result']
            with patch('print_service.remote_documents.httpx.AsyncClient',factory):
                uploaded=call('upload_pdf',{'file':{'download_url':'https://files.oaiusercontent.com/x','file_id':'attachment-1'}})
            self.assertFalse(uploaded.get('isError',False),uploaded)
            document_id=uploaded['structuredContent']['document_id']
            first=call('print_document',{'document_id':document_id,'request_id':'remote-once'})
            self.assertFalse(first.get('isError',False),first)
            again=call('print_document',{'document_id':document_id,'request_id':'remote-once'})
            self.assertTrue(again['structuredContent']['replayed'])
            self.assertNotIn('document_path',first['structuredContent'])
            self.assertEqual((self.root/'fake-submissions.log').read_text().splitlines(),['submitted'])
            revoked=client.post('/revoke',data={'token':token['access_token'],'client_id':'test-client'})
            self.assertEqual(revoked.status_code,200,revoked.text)
            self.assertEqual(client.post('/mcp',headers=headers,json={}).status_code,401)

    def test_bad_password_csrf_redirect_and_host(self):
        with TestClient(self.app,base_url=self.oauth.origin) as client:
            self.assertEqual(self.authorize(client,password='wrong').status_code,403)
            bad=client.get('/authorize',params={'response_type':'code','client_id':'test-client','redirect_uri':'https://evil.example/callback','scope':'printer','code_challenge':'a'*43,'code_challenge_method':'S256','resource':self.oauth.resource},follow_redirects=False)
            self.assertEqual(bad.status_code,400)
            response=self.authorize(client)
            code=parse_qs(urlsplit(json.loads(re.search(r'window\.location\.replace\((.*?)\);',response.text)[1])).query)['code'][0]
            self.assertEqual(self.token(client,code,verifier='wrong').status_code,400)
            self.assertIsNone(asyncio.run(self.oauth.load_access_token('bad-token')))
            self.assertEqual(client.post('/oauth/login?request=bad',data={}).status_code,400)
            self.assertEqual(client.post('/token',content=b'x'*65537).status_code,413)
            pending='csrf-test'
            self.oauth.put(pending,'pending',{'client_id':'test-client','redirect_uri':'https://client.example.com/callback'},600)
            page=client.get('/oauth/login?request='+pending)
            self.assertEqual(page.status_code,200)
            self.assertEqual(client.post('/oauth/login?request='+pending,data={'csrf':'wrong','password':self.password},headers={'Origin':self.oauth.origin}).status_code,403)
            # A valid token cannot bypass MCP host validation.
            token=self.token(client,code).json()['access_token']
            denied=client.post('/mcp',headers={'Host':'evil.example','Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'},json={})
            self.assertEqual(denied.status_code,421)

    def test_expiry_restart_and_rotation(self):
        data={'client_id':'test-client','scopes':['printer'],'resource':self.oauth.resource,'credential':self.hashed,'family':'family'}
        self.oauth.put('family','family',{},3600)
        self.oauth.put('access','access',data,3600)
        restarted=PrinterOAuth(self.root,self.oauth.origin,self.hashed)
        self.assertIsNotNone(asyncio.run(restarted.load_access_token('access')))
        self.assertIsNone(asyncio.run(PrinterOAuth(self.root,self.oauth.origin,'rotated').load_access_token('access')))
        self.oauth.put('expired','access',data,-1)
        self.assertIsNone(asyncio.run(restarted.load_access_token('expired')))
        asyncio.run(restarted.revoke_token(asyncio.run(restarted.load_access_token('access'))))
        self.assertIsNone(asyncio.run(restarted.load_access_token('access')))

    def test_rejected_attachment_diagnostics_hide_signed_url(self):
        documents=RemoteDocuments(self.service)
        for url,detail in [('sandbox:/mnt/data/private.pdf','sandbox'),
                           ('https://other.example/private.pdf?sig=do-not-expose','other.example')]:
            with self.assertRaises(PrintError) as caught:
                asyncio.run(documents.receive(url))
            message=str(caught.exception)
            self.assertIn(detail,message)
            self.assertNotIn('private.pdf',message)
            self.assertNotIn('do-not-expose',message)

    def test_observed_delivery_hosts_and_exact_host_boundary(self):
        for host in ('oaisdmntprindiasocentral.blob.core.windows.net',
                     'sdmntprindiasocentral.oaiusercontent.com'):
            with self.subTest(host=host):
                self.check_delivery_host(host)

    def check_delivery_host(self, host):
        pdf=self.root/'azure-source.pdf'
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.write(pdf)
        documents=RemoteDocuments(self.service)
        real_client=httpx.AsyncClient
        seen=[]
        def download(request):
            seen.append(request.url.host)
            return httpx.Response(200,content=pdf.read_bytes())
        with patch('print_service.remote_documents.httpx.AsyncClient',lambda **kwargs:real_client(transport=httpx.MockTransport(download),**kwargs)):
            result=asyncio.run(documents.receive('https://'+host+'/container/file.pdf?sig=private'))
        self.assertEqual(seen,[host])
        self.assertEqual(result['pages'],1)
        self.assertEqual(Path(documents.path(result['document_id'])).read_bytes(),pdf.read_bytes())
        self.assertNotIn('sig',json.dumps(result))
        for url in ['https://oaismntprindiasocentral.blob.core.windows.net/x',
                    'https://other.blob.core.windows.net/x',
                    'https://other.oaiusercontent.com/x',
                    'https://'+host+'.evil.example/x',
                    'http://'+host+'/x',
                    'https://user@'+host+'/x',
                    'https://'+host+':8443/x']:
            with self.assertRaises(PrintError): asyncio.run(documents.receive(url))
        self.assertFalse((self.root/'fake-submissions.log').exists())

    def test_pdf_delivery_validation_and_document_ids(self):
        pdf=self.root/'source.pdf'
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.write(pdf)
        documents=RemoteDocuments(self.service)
        real_client=httpx.AsyncClient
        def download(request):
            return httpx.Response(200,content=pdf.read_bytes())
        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(download),**kwargs)
        with patch('print_service.remote_documents.httpx.AsyncClient',client_factory):
            first=asyncio.run(documents.receive('https://files.oaiusercontent.com/test.pdf?secret=x'))
            second=asyncio.run(documents.receive('https://files.oaiusercontent.com/test.pdf?secret=y'))
        self.assertEqual(first['document_id'],second['document_id'])
        self.assertEqual(first['pages'],1)
        self.assertEqual(Path(documents.path(first['document_id'])).read_bytes(),pdf.read_bytes())
        for url in ['http://files.oaiusercontent.com/x','https://localhost/x','https://files.oaiusercontent.com.evil.com/x','https://user@files.oaiusercontent.com/x']:
            with self.assertRaises(PrintError): asyncio.run(documents.receive(url))
        with self.assertRaises(PrintError): documents.path('../../source')
        def redirect(request): return httpx.Response(302,headers={'Location':'http://127.0.0.1/'})
        with patch('print_service.remote_documents.httpx.AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(redirect),**kw)):
            with self.assertRaises(PrintError): asyncio.run(documents.receive('https://files.openai.com/test'))
        self.assertEqual(len(list(documents.directory.iterdir())),1)


if __name__ == '__main__': unittest.main()
