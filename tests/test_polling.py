import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import unittest
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch
import httpx
from pypdf import PdfWriter
from mcp.shared.auth import OAuthClientInformationFull
from print_service.cloud_relay import create_relay, Mailbox
from print_service.mac_worker import PollingWorker, lock_worker
from print_service.remote_server import create_app
from print_service.remote_auth import PrinterOAuth
from print_service.service import PrintService
from print_service.storage import JobStore
from mcp_fixture import FakeAdapter


class MailboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_capacity_timeout_and_single_delivery(self):
        mailbox=Mailbox(timeout=.04,capacity=1)
        self.assertEqual((await mailbox.forward({}))[1],503)
        mailbox.poll()
        first=asyncio.create_task(mailbox.forward({'path':'/mcp'}))
        await asyncio.sleep(0)
        self.assertEqual((await mailbox.forward({}))[1],429)
        envelope=mailbox.poll()
        self.assertIsNotNone(envelope)
        self.assertIsNone(mailbox.poll())
        self.assertFalse(mailbox.complete({**envelope,'lease':'wrong'}))
        self.assertEqual((await first)[1],504)
        self.assertFalse(mailbox.complete(envelope))
        self.assertEqual(len(mailbox.pending),0)

    async def test_result_and_cancellation_cleanup(self):
        mailbox=Mailbox(timeout=1)
        mailbox.poll()
        task=asyncio.create_task(mailbox.forward({'path':'/mcp'}))
        await asyncio.sleep(0)
        envelope=mailbox.poll()
        result={**envelope,'status':200,'body':'','headers':[]}
        self.assertTrue(mailbox.complete(result))
        self.assertTrue(mailbox.complete(result))
        self.assertEqual((await task)[0]['status'],200)
        self.assertEqual(len(mailbox.pending),0)
        task=asyncio.create_task(mailbox.forward({}))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(len(mailbox.pending),0)


class PollingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.origin='https://printer.example.com'
        self.token=secrets.token_urlsafe(48)
        self.password='test-printer-password-long'
        salt=secrets.token_bytes(16)
        hashed=salt.hex()+':'+hashlib.scrypt(self.password.encode(),salt=salt,n=16384,r=8,p=1).hex()
        (self.root/'remote-config.json').write_text(json.dumps({'password_hash':hashed}))
        oauth=PrinterOAuth(self.root,self.origin,hashed)
        client=OAuthClientInformationFull(client_id='test-client',redirect_uris=['https://client.example.com/callback'],token_endpoint_auth_method='none',scope='printer')
        oauth.put('client:test-client','client',client.model_dump(mode='json'),3600)
        self.oauth=oauth
        service=PrintService(FakeAdapter(self.root),store=JobStore(self.root))
        self.local=create_app(self.root,self.origin,service=service)
        self.mailbox=Mailbox(timeout=2)
        self.relay=create_relay(self.token,self.origin,mailbox=self.mailbox)
        self.transport=httpx.ASGITransport(app=self.relay)
        self.browser=httpx.AsyncClient(transport=self.transport,base_url=self.origin,follow_redirects=False)
        self.worker=PollingWorker(self.origin,self.token,self.local,interval=.01,transport=self.transport)
        self.runner=asyncio.create_task(self.worker.run())
        for _ in range(100):
            if self.mailbox.online(): break
            await asyncio.sleep(.01)
        self.assertTrue(self.mailbox.online())

    async def asyncTearDown(self):
        self.worker.stop.set()
        await asyncio.wait_for(self.runner,5)
        await self.browser.aclose()

    async def login(self):
        verifier=secrets.token_urlsafe(32)
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        params={'response_type':'code','client_id':'test-client','redirect_uri':'https://client.example.com/callback',
                'scope':'printer','state':'test-state','resource':self.origin+'/mcp','code_challenge':challenge,'code_challenge_method':'S256'}
        response=await self.browser.get('/authorize',params=params)
        self.assertEqual(response.status_code,302,response.text)
        location=response.headers['location']
        page=await self.browser.get(location)
        self.assertEqual(page.status_code,200,page.text)
        csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
        response=await self.browser.post(location,data={'csrf':csrf,'password':self.password},headers={'Origin':self.origin})
        self.assertEqual(response.status_code,200,response.text)
        callback=parse_qs(urlsplit(json.loads(re.search(r'window\.location\.replace\((.*?)\);',response.text)[1])).query)
        self.assertEqual(callback['state'],['test-state'])
        response=await self.browser.post('/token',data={'grant_type':'authorization_code','code':callback['code'][0],
            'code_verifier':verifier,'client_id':'test-client','redirect_uri':'https://client.example.com/callback','resource':self.origin+'/mcp'})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['access_token']

    async def tool(self,token,name,arguments):
        response=await self.browser.post('/mcp',headers={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'},
            json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['result']

    async def test_oauth_upload_print_retry_and_status_through_polling(self):
        discovery=await self.browser.get('/.well-known/oauth-authorization-server')
        self.assertEqual(discovery.status_code,200)
        self.assertEqual((await self.browser.post('/mcp',json={})).status_code,401)
        token=await self.login()
        pdf=self.root/'source.pdf'
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.write(pdf)
        real_client=httpx.AsyncClient
        def factory(**kwargs):
            if kwargs.get('base_url'): return real_client(**kwargs)
            return real_client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=pdf.read_bytes())),**kwargs)
        with patch('print_service.remote_documents.httpx.AsyncClient',factory):
            uploaded=await self.tool(token,'upload_pdf',{'file':{'download_url':'https://files.oaiusercontent.com/test','file_id':'file-1'}})
        self.assertFalse(uploaded.get('isError',False),uploaded)
        args={'document_id':uploaded['structuredContent']['document_id'],'request_id':'polling-print-once'}
        first=await self.tool(token,'print_document',args)
        self.assertFalse(first.get('isError',False),first)
        again=await self.tool(token,'print_document',args)
        self.assertTrue(again['structuredContent']['replayed'])
        self.assertEqual(first['structuredContent']['job_id'],again['structuredContent']['job_id'])
        self.assertNotIn('document_path',first['structuredContent'])
        status=await self.tool(token,'get_print_job',{'job_id':first['structuredContent']['job_id']})
        self.assertEqual(status['structuredContent']['state'],'active')
        self.assertEqual((self.root/'fake-submissions.log').read_text().splitlines(),['submitted'])
        response=await self.browser.post('/revoke',data={'client_id':'test-client','token':token})
        self.assertEqual(response.status_code,200)
        self.assertIsNone(await self.oauth.load_access_token(token))

    async def test_connection_and_queue_status_through_relay(self):
        token=await self.login()
        connection=await self.tool(token,'test_connection',{})
        self.assertTrue(connection['structuredContent']['connected'])
        self.assertFalse(connection['structuredContent']['printer_checked'])
        status=await self.tool(token,'get_printer_status',{})
        self.assertEqual(status['structuredContent']['printer_id'],'FakePrinter')
        self.assertEqual(status['structuredContent']['state'],'idle')
        self.assertFalse(status['structuredContent']['physical_connection_verified'])
        self.assertFalse((self.root/'fake-submissions.log').exists())
        self.assertEqual(list((self.root/'spool').iterdir()),[])

    async def test_worker_auth_host_and_endpoint_restrictions(self):
        self.assertEqual((await self.browser.post('/worker/poll')).status_code,401)
        self.assertEqual((await self.browser.post('/worker/results',json={})).status_code,401)
        self.assertEqual((await self.browser.get('/arbitrary-file')).status_code,404)
        self.assertEqual((await self.browser.get('/mcp')).status_code,405)
        self.assertEqual((await self.browser.get('/authorize',headers={'Host':'evil.example'})).status_code,421)
        self.assertEqual((await self.browser.post('/token',content=b'x'*65537)).status_code,413)
        response=await self.browser.post('/worker/results',headers={'Authorization':'Bearer '+self.token},json={})
        self.assertEqual(response.status_code,400)
        self.assertFalse((self.root/'fake-submissions.log').exists())

    async def test_cookie_isolation_between_public_requests(self):
        # A browser with no cookie must not inherit the worker HTTP client's cookie jar.
        pending='cookie-test'
        self.oauth.put(pending,'pending',{'client_id':'test-client','redirect_uri':'https://client.example.com/callback'},600)
        page=await self.browser.get('/oauth/login?request='+pending)
        csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
        self.browser.cookies.clear()
        response=await self.browser.post('/oauth/login?request='+pending,data={'csrf':csrf,'password':self.password},headers={'Origin':self.origin})
        self.assertEqual(response.status_code,403,response.text)

    async def test_new_cloud_instance_fails_closed_and_local_worker_lock(self):
        other=create_relay(self.token,self.origin,mailbox=Mailbox(timeout=.02))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other),base_url=self.origin) as client:
            self.assertEqual((await client.post('/mcp',json={})).status_code,503)
        token=await self.login()
        self.assertIsNotNone(await self.oauth.load_access_token(token))
        lock=lock_worker(self.root)
        try:
            with self.assertRaises(RuntimeError): lock_worker(self.root)
        finally: lock.close()
        lock=lock_worker(self.root);lock.close()

    async def test_print_success_with_lost_result_does_not_reprint(self):
        token=await self.login()
        pdf=self.root/'source.pdf'
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.write(pdf)
        documents=self.root/'documents'
        digest=hashlib.sha256(pdf.read_bytes()).hexdigest()
        (documents/(digest+'.pdf')).write_bytes(pdf.read_bytes())
        args={'document_id':digest,'request_id':'lost-result'}
        self.mailbox.timeout=.08
        original=self.mailbox.complete
        with patch.object(self.mailbox,'complete',return_value=False):
            response=await self.browser.post('/mcp',headers={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'},
                json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'print_document','arguments':args}})
        self.assertEqual(response.status_code,504,response.text)
        self.mailbox.timeout=2
        replay=await self.tool(token,'print_document',args)
        self.assertTrue(replay['structuredContent']['replayed'])
        self.assertEqual((self.root/'fake-submissions.log').read_text().splitlines(),['submitted'])


if __name__ == '__main__': unittest.main()
