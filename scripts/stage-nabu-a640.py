#!/usr/bin/env python3
"""Verify all four device-pinned A640 inputs before staging any for the kernel."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile

BASE = ('https://raw.githubusercontent.com/hxfuxyy/iPadOS-nabu/'
        '605a4b482ce32ae9aeb99ce064e20d46ee93a6eb/firmware/nabu/fw/')
FILES = ('a640_gmu.bin', 'a630_sqe.fw', 'a640_zap.mdt', 'a640_zap.b02')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device', type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--source', type=Path, help='local vendor firmware directory')
    source.add_argument('--fetch', action='store_true', help='use the pinned HakiOS nabu snapshot')
    args = parser.parse_args()
    pins = {}
    for line in (args.device / 'proprietary-files.txt').read_text(encoding='utf-8').splitlines():
        if line.strip() and not line.lstrip().startswith('#'):
            path, _, digest, _ = (s.strip() for s in line.split('|'))
            if path in pins:
                raise SystemExit(f'Duplicate firmware pin: {path}')
            pins[path] = digest
    cache = args.device / '.cache/firmware'
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        for name in FILES:
            item = Path(tmp) / name
            if args.source:
                item.write_bytes((args.source / name).read_bytes())
            else:
                subprocess.run(['curl', '--fail', '--silent', '--show-error', '--retry', '3',
                                '--max-time', '60', '--output', item, BASE + name], check=True)
            if hashlib.sha256(item.read_bytes()).hexdigest() != pins.get('.cache/firmware/' + name):
                raise SystemExit(f'Missing pin or SHA-256 mismatch: {name}')
            print(f'Verified {name} ({item.stat().st_size} bytes)')
        for name in FILES:
            (Path(tmp) / name).replace(cache / name)


if __name__ == '__main__':
    main()
