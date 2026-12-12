#!/usr/bin/env python3
"""Build and inspect the pinned original brlaser locally. Never installs or prints."""
from pathlib import Path
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / 'artifacts/source-review'
SOURCE = REVIEW / 'original'
OUT = ROOT / 'artifacts/macos-build'
BUILD = OUT / 'build'
STAGE = OUT / 'staging'
PLANNED_FILTER = '/Library/Printers/MCPPrinter/rastertobrlaser'


def main():
    if os.geteuid() == 0:
        raise SystemExit('Run as your normal user. This script does not install anything.')
    manifest = json.loads((REVIEW / 'original-manifest.json').read_text())
    for item in manifest['files']:
        actual = hashlib.sha256((SOURCE / item['path']).read_bytes()).hexdigest()
        if actual != item['sha256']:
            raise SystemExit('Source differs from reviewed snapshot: ' + item['path'])
    BUILD.mkdir(parents=True, exist_ok=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, LC_ALL='C', LANG='C')
    # Keep compiler-generated caches in the project, not system locations.
    env['CLANG_MODULE_CACHE_PATH'] = str(BUILD / 'module-cache')
    commands = []
    logs = []

    def run(args, expected=0):
        args = [str(a) for a in args]
        commands.append(args)
        result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        logs.append('$ ' + shlex.join(args) + '\n' + result.stdout + result.stderr + '\nexit=' + str(result.returncode) + '\n')
        (OUT / 'build.log').write_text('\n'.join(logs))
        (OUT / 'commands.json').write_text(json.dumps(commands, indent=2))
        print(Path(args[0]).name, 'exit', result.returncode, flush=True)
        accepted = (expected,) if isinstance(expected, int) else expected
        if result.returncode not in accepted:
            print(result.stdout + result.stderr)
            raise SystemExit('Command failed; see artifacts/macos-build/build.log')
        return result.stdout + result.stderr

    arch = run(['/usr/bin/uname', '-m']).strip()
    sdk = run(['/usr/bin/xcrun', '--show-sdk-path']).strip()
    cxx = run(['/usr/bin/xcrun', '--find', 'clang++']).strip()
    cups_cflags = shlex.split(run(['/usr/bin/cups-config', '--cflags']).strip())
    cups_ldflags = shlex.split(run(['/usr/bin/cups-config', '--ldflags']).strip())
    cups_libs = shlex.split(run(['/usr/bin/cups-config', '--image', '--libs']).strip())
    compiler_version = run([cxx, '--version'])
    (BUILD / 'config.h').write_text((SOURCE / 'config.h.in').read_text().replace('@CMAKE_PROJECT_NAME@', 'brlaser').replace('@BRLASER_VERSION@', '6'))
    common = [cxx, '-std=c++11', '-arch', arch, '-isysroot', sdk, '-isystem', str(Path(sdk) / 'usr/include/c++/v1'), '-O2', '-g', '-Wall', '-Wextra', '-Wno-missing-braces', '-Wformat', '-Werror=format-security', '-fstack-protector-strong', '-D_FORTIFY_SOURCE=2', '-UNDEBUG', '-I', BUILD, '-I', SOURCE / 'src']
    engine = [SOURCE / 'src' / f for f in ['main.cc', 'job.cc', 'line.cc', 'debug.cc']]
    executable = STAGE / 'rastertobrlaser'
    run(common + cups_cflags + engine + cups_ldflags + cups_libs + ['-o', executable])
    tests = {
        'test_lest': ['test/test_lest.cc'],
        'test_line': ['test/test_line.cc', 'src/line.cc'],
        'test_block': ['test/test_block.cc'],
        'test_job': ['test/test_job.cc', 'src/job.cc', 'src/line.cc'],
    }
    for name, files in tests.items():
        test = BUILD / name
        run(common + [SOURCE / f for f in files] + ['-o', test])
        run([test])

    # Preserve common upstream options and the exact DCP-L2520D stanza only.
    drv = (SOURCE / 'brlaser.drv.in').read_text()
    prefix = drv.split('\n{\n', 1)[0]
    blocks = re.findall(r'^\{\n.*?^\}', drv, re.M | re.S)
    selected = [b for b in blocks if re.search(r'^\s*ModelName "DCP-L2520D"\s*$', b, re.M)]
    if len(selected) != 1:
        raise SystemExit('Expected exactly one DCP-L2520D definition')
    model_drv = prefix + '\n' + selected[0] + '\n'
    model_drv = model_drv.replace('@CMAKE_PROJECT_NAME@', 'brlaser').replace('@BRLASER_VERSION@', '6')
    model_drv = model_drv.replace('Filter application/vnd.cups-raster 33 rastertobrlaser', 'Filter application/vnd.cups-raster 33 ' + PLANNED_FILTER)
    drv_file = BUILD / 'dcp-l2520d-macos.drv'
    drv_file.write_text(model_drv)
    ppd_dir = BUILD / 'ppd'
    ppd_dir.mkdir(exist_ok=True)
    run(['/usr/bin/ppdc', '-d', ppd_dir, drv_file])
    ppds = list(ppd_dir.glob('*.ppd'))
    if len(ppds) != 1 or ppds[0].name != 'brl2520d.ppd':
        raise SystemExit('Expected only brl2520d.ppd')
    ppd = STAGE / 'MCPPrinter-DCP-L2520D.ppd'
    shutil.copyfile(ppds[0], ppd)
    ppd_text = ppd.read_text()
    assert '*cupsFilter: "application/vnd.cups-raster 33 ' + PLANNED_FILTER + '"' in ppd_text
    assert 'DCP-L2520D' in ppd_text
    assert '*DefaultPageSize: A4' in ppd_text
    run(['/usr/bin/codesign', '--force', '--sign', '-', executable])
    staged_root = OUT / 'filesystem-root'
    staged_filter = staged_root / PLANNED_FILTER.lstrip('/')
    staged_filter.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(executable, staged_filter)
    staged_filter.chmod(0o755)
    staged_ppd = staged_root / 'Library/Printers/PPDs/Contents/Resources' / ppd.name
    staged_ppd.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ppd, staged_ppd)
    if Path('/usr/bin/cupstestppd').exists():
        ppd_check = run(['/usr/bin/cupstestppd', '-R', staged_root, '-v', ppd], expected=(0, 4))
        if '**FAIL**' in ppd_check:
            failures = [line.strip() for line in ppd_check.splitlines() if '**FAIL**' in line]
            if len(failures) != 1 or 'Bad permissions on cupsFilter file' not in failures[0]:
                raise SystemExit('Unexpected PPD validation failure: ' + ppd_check)
        run(['/usr/bin/cupstestppd', '-I', 'filters', '-v', ppd])
    run(['/usr/bin/codesign', '--verify', '--strict', '--verbose=2', executable])
    binary_info = run(['/usr/bin/file', executable])
    libraries = run(['/usr/bin/otool', '-L', executable])
    symbols = run(['/usr/bin/nm', '-u', executable])
    usage = run([executable], expected=1)
    assert 'This program is a CUPS filter' in usage
    assert 'rastertobrlaser job-id' in usage
    for name in ['COPYING', 'README.md']:
        shutil.copyfile(SOURCE / name, STAGE / name)
    output = {
        'source_repository': manifest['repository'], 'source_commit': manifest['commit'],
        'source_hashes_verified': True, 'ppd_conformance_without_filter_install_checks': True, 'system_filter_ownership_validation': 'Deferred until installation; staged files intentionally owned by current user', 'architecture': arch, 'sdk': sdk,
        'compiler': compiler_version, 'upstream_test_executables_passed': list(tests),
        'binary_info': binary_info, 'linked_libraries': libraries,
        'planned_filter_path': PLANNED_FILTER,
        'installed': False, 'printer_queue_created': False, 'print_jobs_submitted': False,
        'files': [{'path': str(p.relative_to(ROOT)), 'bytes': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()} for p in sorted(STAGE.iterdir()) if p.is_file()],
    }
    (OUT / 'build-manifest.json').write_text(json.dumps(output, indent=2))
    print('Local build, four upstream tests, and inspection complete. No installation or printing.')


if __name__ == '__main__':
    main()
