"""Small shared UI; public setup never reads local credentials or printer state."""
import html
import json
import os
from pathlib import Path
from starlette.responses import FileResponse, HTMLResponse
from starlette.routing import Route

WEB = Path(__file__).with_name('web')


def template(name, **values):
    text = (WEB / name).read_text(encoding='utf-8')
    for key, value in values.items():
        text = text.replace('{{' + key + '}}', html.escape(str(value), quote=True))
    return text


def page(title, content, *, layout='auth-layout'):
    return template('base.html', TITLE=title, LAYOUT=layout).replace('{{CONTENT}}', content)


def browser_headers(*, form=False, nonce=None):
    script = "'nonce-" + nonce + "' 'self'" if nonce else "'self'"
    return {'Cache-Control':'no-store', 'Referrer-Policy':'strict-origin' if form else 'no-referrer',
            'X-Content-Type-Options':'nosniff',
            'Content-Security-Policy':"default-src 'none'; style-src 'self'; script-src " + script
                + "; frame-ancestors 'none'; base-uri 'none'; form-action " + ("'self'" if form else "'none'")}


def login_page(client_id, csrf, *, error='', status=200):
    content=template('login.html', CLIENT_ID=client_id, CSRF=csrf)
    error_html=('<div id="login-error" class="error-message" role="alert">'+html.escape(error)+'</div>') if error else ''
    content=content.replace('{{ERROR}}',error_html).replace('{{ERROR_ATTRS}}', 'aria-invalid="true" aria-describedby="login-error"' if error else '')
    return HTMLResponse(page('Authorize connection',content),status_code=status,headers=browser_headers(form=True))


def message_page(heading, message, *, status=400, target=None, nonce=None):
    content=template('message.html', EYEBROW='CONNECTION STATUS', HEADING=heading, MESSAGE=message)
    if target is not None:
        action='<a class="primary-button" rel="noreferrer" href="'+html.escape(target,quote=True)+'">Continue to your client</a>'
        navigation='<script nonce="'+nonce+'">window.location.replace('+json.dumps(target).replace('<','\\u003c')+');</script>'
    else:
        action='<a class="secondary-link" href="/setup">View connection details →</a>'
        navigation=''
    content=content.replace('{{ACTION}}',action).replace('{{NAVIGATION}}',navigation)
    return HTMLResponse(page(heading,content),status_code=status,headers=browser_headers(nonce=nonce))


def ui_routes(origin):
    async def setup(request):
        client_id=os.environ.get('MCP_PRINTER_CLIENT_ID','printer-chatgpt')
        content=template('setup.html',MCP_URL=origin.rstrip('/')+'/mcp',CLIENT_ID=client_id)
        return HTMLResponse(page('Connection setup',content,layout='setup-layout'),headers=browser_headers())

    async def asset(request):
        filename=request.path_params['filename']
        if filename not in {'styles.css','app.js'}:
            from starlette.responses import Response
            return Response(status_code=404)
        return FileResponse(WEB/filename,headers={'X-Content-Type-Options':'nosniff','Cache-Control':'public, max-age=3600'})

    return [Route('/setup',setup), Route('/ui/{filename}',asset)]
