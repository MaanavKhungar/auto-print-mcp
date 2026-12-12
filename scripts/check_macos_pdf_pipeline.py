#!/usr/bin/env python3
"""Exercise PDF -> CUPS raster -> brlaser output files, without a printer or queue."""
from pathlib import Path
import hashlib
import json
import os
import subprocess

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'artifacts/macos-build'
CHECK = OUT / 'offline-check'
CHECK.mkdir(parents=True, exist_ok=True)
pdf = ROOT / 'artifacts/printer-tests/print-test-1.pdf'
ppd = OUT / 'staging/MCPPrinter-DCP-L2520D.ppd'
exe = OUT / 'staging/rastertobrlaser'
raster = CHECK / 'print-test-1.raster'
encoded = CHECK / 'print-test-1.brlaser'
env = dict(os.environ, LC_ALL='C', LANG='C')
first = ['/usr/sbin/cupsfilter', '-p', str(ppd), '-m', 'application/vnd.cups-raster', '-o', 'Resolution=600dpi', str(pdf)]
with raster.open('wb') as stream:
    result = subprocess.run(first, stdout=stream, stderr=subprocess.PIPE, env=env, timeout=60)
(CHECK / 'rasterization.log').write_bytes(result.stderr)
if result.returncode:
    raise SystemExit('Rasterization failed; see rasterization.log')
second = [str(exe), '1', 'local-test', 'Offline build check', '1', '', str(raster)]
with encoded.open('wb') as stream:
    result = subprocess.run(second, stdout=stream, stderr=subprocess.PIPE, env=env, timeout=60)
(CHECK / 'encoding.log').write_bytes(result.stderr)
if result.returncode:
    raise SystemExit('Encoding failed; see encoding.log')
data = encoded.read_bytes()
assert b'@PJL JOB NAME=' in data and b'@PJL EOJ NAME=' in data
assert result.stderr.count(b'PAGE: ') == 1
report = {'pdf': str(pdf.relative_to(ROOT)), 'raster_bytes': raster.stat().st_size,
          'encoded_bytes': len(data), 'pages_reported': 1,
          'encoded_sha256': hashlib.sha256(data).hexdigest(),
          'commands': [first, second], 'print_jobs_submitted': False,
          'limitation': 'Confirms offline conversion only; no physical printer or installed CUPS filter was used.'}
(CHECK / 'result.json').write_text(json.dumps(report, indent=2))
print(json.dumps(report, indent=2))
