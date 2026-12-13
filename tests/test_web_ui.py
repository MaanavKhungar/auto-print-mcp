import asyncio
import re
from unittest.mock import patch
from starlette.testclient import TestClient
import unittest
import test_remote as remote_fixture
from print_service.cloud_relay import create_relay, Mailbox
from print_service.web_ui import login_page, message_page


class WebUITests(unittest.TestCase):
    setUp = remote_fixture.RemoteTests.setUp
    authorize = remote_fixture.RemoteTests.authorize
    def test_setup_is_available_without_worker_and_has_only_connection_details(self):
        mailbox=Mailbox()
        relay=create_relay('x'*48,self.oauth.origin,mailbox=mailbox)
        with TestClient(relay,base_url=self.oauth.origin) as client:
            response=client.get('/setup')
            self.assertEqual(response.status_code,200)
            self.assertIn('value="https://printer.example.com/mcp"',response.text)
            self.assertIn('value="printer-chatgpt"',response.text)
            self.assertIn('callback (redirect) URI',response.text)
            self.assertIn('leave blank',response.text)
            self.assertNotIn('<form',response.text)
            self.assertNotIn('PowerShell',response.text)
            self.assertNotIn('worker-token',response.text)
            self.assertNotIn(self.hashed,response.text)
            self.assertEqual(len(mailbox.pending),0)
            self.assertFalse(mailbox.online())
            self.assertEqual(response.headers['cache-control'],'no-store')
            self.assertIn("frame-ancestors 'none'",response.headers['content-security-policy'])
            self.assertEqual(client.post('/setup').status_code,404)
            for name in ['styles.css','app.js']:
                asset=client.get('/ui/'+name)
                self.assertEqual(asset.status_code,200)
                self.assertEqual(asset.headers['x-content-type-options'],'nosniff')
            for path in ['/ui/base.html','/ui/remote_auth.py','/data/remote-config.json']:
                self.assertEqual(client.get(path).status_code,404)

    def test_setup_escapes_config_and_uses_configured_origin(self):
        with patch.dict('os.environ',{'MCP_PRINTER_CLIENT_ID':'<script>alert(1)</script>'}):
            with TestClient(self.app,base_url=self.oauth.origin) as client:
                response=client.get('/setup',headers={'Host':'attacker.example'})
                self.assertIn('https://printer.example.com/mcp',response.text)
                self.assertNotIn('https://attacker.example/mcp',response.text)
                self.assertIn('&lt;script&gt;',response.text)
                self.assertNotIn('<script>alert',response.text)

    def test_wrong_password_can_retry_in_place_with_fresh_csrf(self):
        with TestClient(self.app,base_url=self.oauth.origin) as client:
            response=self.authorize(client,password='incorrect')
            self.assertEqual(response.status_code,403)
            self.assertIn('role="alert"',response.text)
            self.assertIn('aria-invalid="true"',response.text)
            self.assertIn('Incorrect printer password',response.text)
            self.assertNotIn('value="incorrect"',response.text)
            csrf=re.search(r'name="csrf" value="([^"]+)"',response.text)[1]
            pending_cookie=client.cookies.get('__Host-printer-oauth')
            self.assertEqual(csrf,pending_cookie)
            # Recover the still-valid pending login from the generated csrf grant.
            pending=self.oauth.read('csrf:'+csrf,'csrf')['request']
            success=client.post('/oauth/login?request='+pending,data={'csrf':csrf,'password':self.password},
                                headers={'Origin':self.oauth.origin},follow_redirects=False)
            self.assertEqual(success.status_code,200)
            self.assertIn('window.location.replace',success.text)
            self.assertNotIn('<form',success.text)

    def test_login_and_expiry_pages_have_shared_assets_and_safe_text(self):
        response=login_page('<img src=x onerror=alert(1)>','nonce')
        self.assertIn('&lt;img',response.body.decode())
        self.assertNotIn('<img src=x',response.body.decode())
        with TestClient(self.app,base_url=self.oauth.origin) as client:
            response=client.get('/oauth/login?request=expired')
            self.assertEqual(response.status_code,400)
            self.assertIn('Connection expired',response.text)
            self.assertIn('/ui/styles.css',response.text)
            self.assertIn('Return to your AI client',response.text)
            self.assertNotIn('<form',response.text)
