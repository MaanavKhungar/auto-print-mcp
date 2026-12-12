"""Bounded PDF delivery from trusted ChatGPT file hosts; never log signed URLs."""
import hashlib
import os
import re
import tempfile
from urllib.parse import urlsplit
import httpx
from .errors import PrintError


class RemoteDocuments:
    def __init__(self,service):
        self.service=service
        self.directory=service._store().data_dir / 'documents'
        self.directory.mkdir(mode=0o700,exist_ok=True)

    def path(self,document_id):
        if not re.fullmatch(r'[0-9a-f]{64}',document_id):
            raise PrintError('invalid_document_id','Use a document_id returned by upload_pdf.')
        path=self.directory / (document_id+'.pdf')
        if not path.is_file():
            raise PrintError('document_not_found','Upload this PDF first.')
        return str(path)

    async def receive(self,url):
        try:
            parsed=urlsplit(url)
            port=parsed.port
        except ValueError:
            raise PrintError('invalid_download_url','Invalid HTTPS attachment URL.') from None
        if (parsed.scheme != 'https' or parsed.hostname not in {'files.oaiusercontent.com','files.openai.com'}
                or port not in {None,443} or parsed.username or parsed.password or parsed.fragment):
            raise PrintError('invalid_download_url','Only HTTPS ChatGPT attachment URLs are accepted.')
        path=None
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory,suffix='.pdf',delete=False) as output:
                path=output.name
                digest=hashlib.sha256()
                size=0
                async with httpx.AsyncClient(trust_env=False,follow_redirects=False,timeout=30) as client:
                    async with client.stream('GET',url) as response:
                        if response.status_code != 200:
                            raise PrintError('download_failed','Attachment unavailable; reattach the PDF. Redirects are not accepted.')
                        async for chunk in response.aiter_bytes():
                            size+=len(chunk)
                            if size > self.service.max_pdf_bytes:
                                raise PrintError('document_too_large','PDF exceeds the 25 MiB limit.')
                            digest.update(chunk)
                            output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            import anyio
            _,pages=await anyio.to_thread.run_sync(self.service._validate_pdf,path)
            document_id=digest.hexdigest()
            os.replace(path,self.directory/(document_id+'.pdf'))
            return {'document_id':document_id,'pages':pages,'bytes':size}
        except PrintError:
            raise
        except (httpx.HTTPError,ValueError,OSError) as exc:
            raise PrintError('download_failed','Could not download the attachment. Reattach and retry.') from None
        finally:
            if path and os.path.exists(path): os.unlink(path)
