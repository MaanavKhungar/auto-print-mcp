"""Render a launch agent; do not install or load it automatically."""
import argparse
from pathlib import Path
import plistlib
from print_service.remote_server import check_origin


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--public-url',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    origin=check_origin(args.public_url)
    root=Path(__file__).resolve().parents[1]
    data=root/'data'
    data.mkdir(mode=0o700,exist_ok=True)
    log=data/'logs'
    log.mkdir(mode=0o700,exist_ok=True)
    plist={'Label':'com.mcpprinter.worker','ProgramArguments':[str(root/'.venv/bin/python'),'-m','print_service.mac_worker',
        '--data-dir',str(data),'run','--public-url',origin],'WorkingDirectory':str(root),
        'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':15,
        'StandardOutPath':str(log/'worker.out.log'),'StandardErrorPath':str(log/'worker.err.log')}
    output=Path(args.output).expanduser()
    with output.open('wb') as stream: plistlib.dump(plist,stream)
    output.chmod(0o600)
    print('Rendered '+str(output)+'. No launch agent was installed or loaded.')


if __name__ == '__main__': main()
