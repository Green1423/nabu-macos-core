#!/usr/bin/env python3
"""Add the signed-policy hash tables (NAME.vroot) to an existing SHNGROOT image."""
import argparse
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

MIB = 1 << 20
BLOCK = 4096


def read_header(handle):
    handle.seek(0)
    header = handle.read(4096)
    if len(header) != 4096 or header[:8] != b'SHNGROOT':
        raise SystemExit('not a SHNGROOT image')
    version, count, image_bytes = struct.unpack_from('<IIQ', header, 8)
    if hashlib.sha256(header[:4064]).digest() != header[4064:4096]:
        raise SystemExit('SHNGROOT header hash is invalid')
    entries = []
    for index in range(count):
        name, offset, size, block, flags, digest, reserved = struct.unpack_from(
            '<32sQQII32s40s', header, 24 + 128 * index)
        name = name.split(b'\0', 1)[0].decode()
        entries.append({'name': name, 'offset': offset, 'size': size,
                        'block': block, 'flags': flags, 'sha256': digest})
    return version, image_bytes, entries


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', required=True, type=Path)
    parser.add_argument('--policies', required=True, type=Path)
    parser.add_argument('--tables', required=True, type=Path)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--reuse', action='store_true')
    args = parser.parse_args()

    tables = args.tables.resolve()
    tables.mkdir(parents=True, exist_ok=True)
    with args.image.open('rb') as image:
        version, image_bytes, entries = read_header(image)
        if image_bytes != args.image.stat().st_size:
            raise SystemExit(f'image_bytes={image_bytes} but file size={args.image.stat().st_size}')
        windows = [entry for entry in entries if entry['flags'] == 1 and entry['block'] == 512]
        if version != 1 or len(windows) != len(entries):
            raise SystemExit('expected a version-1 windows-only SHNGROOT image')
        print(f'image version={version} windows={[entry["name"] for entry in windows]} bytes={image_bytes}')
        objects = []
        for entry in windows:
            name = entry['name']
            policy = args.policies / name
            header = (policy / 'manifest.header.bin').read_bytes()
            report = json.loads((policy / 'verification.json').read_text())
            pin = report['image_sha256']
            if entry['sha256'].hex() != pin:
                raise SystemExit(f'{name}: manifest window hash differs from policy')
            table_path = tables / (name + '.vroot')
            if args.reuse and table_path.is_file():
                table_bytes = table_path.stat().st_size
                table_hash = hashlib.sha256(table_path.read_bytes()).digest()
                image_hash = bytes.fromhex(pin)
                print(f'{name}: reused {table_path} ({table_bytes} bytes), table_hash={table_hash.hex()}')
            else:
                image_hash = hashlib.sha256()
                table_hash = hashlib.sha256()
                blocks = 0
                image.seek(entry['offset'])
                remaining = entry['size']
                temp = table_path.with_suffix('.vroot.tmp')
                with temp.open('wb') as output:
                    while remaining:
                        want = min(MIB, remaining)
                        chunk = image.read(want)
                        if len(chunk) != want:
                            raise SystemExit(f'{name}: short read from image')
                        view = memoryview(chunk)
                        for at in range(0, want, BLOCK):
                            block = view[at:at + BLOCK]
                            if not block:
                                break
                            digest = hashlib.sha256(block).digest()
                            output.write(digest)
                            table_hash.update(digest)
                            blocks += 1
                        image_hash.update(chunk)
                        remaining -= want
                temp.replace(table_path)
                table_bytes = table_path.stat().st_size
                image_hash = image_hash.digest()
                table_hash = table_hash.digest()
                print(f'{name}: blocks={blocks} image_sha={image_hash.hex()} table_bytes={table_bytes} table_hash={table_hash.hex()}')
            if len(header) != 544:
                raise SystemExit(f'{name}: policy header length {len(header)}')
            if header[56:88] != image_hash:
                raise SystemExit(f'{name}: image hash differs from signed policy')
            if header[88:120] != table_hash:
                raise SystemExit(f'{name}: table hash differs from signed policy')
            expected_blocks = json.loads((policy / 'verification.json').read_text())['blocks_verified']
            if table_bytes != expected_blocks * 32:
                raise SystemExit(f'{name}: hash table size differs from blocks_verified')
            if len(table_path.read_bytes()) == table_bytes:
                stored_hash = hashlib.sha256(table_path.read_bytes()).digest()
                if stored_hash != table_hash:
                    raise SystemExit(f'{name}: stored table hash mismatch')
            objects.append({'name': name + '.vroot', 'path': table_path, 'size': table_bytes, 'sha256': table_hash})
        print('all window images and hash tables match the signed policy headers')
        if not args.apply:
            return

        cursor = image_bytes
        if cursor % MIB:
            raise SystemExit('existing image end is not 1 MiB aligned')
        for obj in objects:
            obj['offset'] = cursor
            cursor += (obj['size'] + MIB - 1) // MIB * MIB
        total = cursor
        print(f'objects offsets: ' + ', '.join(f'{obj["name"]}={obj["offset"]}' for obj in objects))
        print(f'new total={total} (+{total - image_bytes} bytes)')

    # Apply by appending the tables at their aligned offsets and writing the new
    # manifest block last, so the old version-1 header stays valid until the end.
    with args.image.open('r+b') as image:
        current_version, current_bytes, current_entries = read_header(image)
        if current_version != 1 or current_bytes != image_bytes or len(current_entries) != len(windows):
            raise SystemExit('image changed while tables were being computed')
        for obj in objects:
            with obj['path'].open('rb') as source:
                image.seek(obj['offset'])
                remaining = obj['size']
                while remaining:
                    chunk = source.read(min(8 * MIB, remaining))
                    if not chunk:
                        raise SystemExit(f'{obj["name"]}: short table read')
                    image.write(chunk)
                    remaining -= len(chunk)
            cursor = obj['offset'] + (obj['size'] + MIB - 1) // MIB * MIB
            padding = cursor - image.tell()
            if padding:
                image.write(bytes(padding))
        image.truncate(total)
        image.flush()
        header = bytearray(4096)
        header[:8] = b'SHNGROOT'
        struct.pack_into('<IIQ', header, 8, 2, len(windows) + len(objects), total)
        for index, entry in enumerate(windows):
            struct.pack_into('<32sQQII32s40s', header, 24 + 128 * index, entry['name'].encode(),
                             entry['offset'], entry['size'], entry['block'], entry['flags'],
                             entry['sha256'], bytes(40))
        for j, obj in enumerate(objects):
            index = len(windows) + j
            struct.pack_into('<32sQQII32s40s', header, 24 + 128 * index, obj['name'].encode(),
                             obj['offset'], obj['size'], 4096, 3, obj['sha256'], bytes(40))
        header[4064:4096] = hashlib.sha256(bytes(header[:4064])).digest()
        image.seek(0)
        image.write(header)
        image.flush()
        os.fsync(image.fileno())
    if args.report:
        with args.image.open('rb') as image:
            image_sha256 = hashlib.file_digest(image, 'sha256').hexdigest()
        report_data = json.loads(args.report.read_text())
        report_data['image_bytes'] = total
        report_data['image_sha256'] = image_sha256
        report_data['manifest_sha256'] = hashlib.sha256(bytes(header)).hexdigest()
        report_data['objects'] = [
            {'name': obj['name'], 'offset': obj['offset'], 'size': obj['size'],
             'sha256': obj['sha256'].hex()}
            for obj in objects
        ]
        args.report.write_text(json.dumps(report_data, indent=2) + '\n')
        print(f'updated report {args.report}: image_sha256={image_sha256}')
    print(f'updated {args.image}: SHNGROOT v2, {len(windows)} windows, {len(objects)} objects, {total} bytes')


if __name__ == '__main__':
    main()
