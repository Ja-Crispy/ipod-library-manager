"""One entry point; every action prepares or reads local files, never syncs a device."""
import argparse
import importlib
import os
import sys

from .config import data_root


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    parser=argparse.ArgumentParser(prog='ipod-library',add_help=False,
        description='Prepare music, plan profiles, audit audio silently, or run a local tracker. Device sync is external.')
    parser.add_argument('--data-root',help='Local collection directory (default: ./ipod-data)')
    parser.add_argument('command',nargs='?',choices=['resolve','download','retry','plan','profile','audit','track'])
    args,remaining=parser.parse_known_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    os.environ['IPOD_LIBRARY_DATA']=str(data_root(args.data_root))
    modules={'resolve':'ipod_music','download':'ipod_music','retry':'retry_music',
             'plan':'planning','profile':'mixed_profile','audit':'silent_audit','track':'progress_server'}
    module=importlib.import_module('.'+modules[args.command],__package__)
    subargs=([args.command] if args.command in ('resolve','download') else [])+remaining
    saved=sys.argv
    try:
        sys.argv=['ipod-library' if args.command in ('resolve','download') else 'ipod-library '+args.command,*subargs]
        return module.main() or 0
    finally:
        sys.argv=saved
