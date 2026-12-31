#!/usr/bin/env python3
"""Build the HakiOS native Metal userland driver for macOS 27 arm64e.

The driver comes from HakiOS (hxfuxyy/iPadOS-nabu, branch 27.2, MIT Metal plugin).
It is a direct Metal -> AIR -> NIR -> ir3 -> PM4 userland driver.  This builder
compiles it against the macOS SDK and links it with a transport for the owner
AGXAccelerator / NativeAdreno kernel ABI v2.

Source trees are fetched/sparse-checked-out under .cache/hackios.  Nothing from
HakiOS is stored in this repository; the exact upstream commit is pinned below.
The output is a 4 KiB-signed macOS bundle named NativeAdrenoMetal.bundle (the
kernel publishes MetalPluginName=NativeAdrenoMetal), ready for make-gpu-addon.py.
"""
import argparse
import hashlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAKIOS_REPOSITORY = 'https://github.com/hxfuxyy/iPadOS-nabu.git'
HAKIOS_BRANCH = '27.2'
HAKIOS_COMMIT = '605a4b482ce32ae9aeb99ce064e20d46ee93a6eb'
MESA_VERSION = '25.0.7'
MESA_TARBALL_SHA256 = '592272df3cf01e85e7db300c449df5061092574d099da275d19e97ef0510f8a6'
MESA_URL = f'https://archive.mesa3d.org/mesa-{MESA_VERSION}.tar.xz'
MESA_PATCHES = (
    'air-frontend.patch',
    'air-ir3.patch',
    'freedreno-darwin.patch',
    'ir3-round-default.patch',
    'ir3-shift-split.patch',
    'ir3-ssbo-subdword.patch',
    'ir3-glass-pressure.patch',
)
MESA_ARCHIVES = (
    'src/compiler/air/libair.a',
    'src/freedreno/ir3/libfreedreno_ir3.a',
    'src/freedreno/isa/libir3encode.a',
    'src/freedreno/isa/libir3decode.a',
    'src/compiler/isaspec/libisaspec.a',
    'src/compiler/nir/libnir.a',
    'src/compiler/libcompiler.a',
    'src/freedreno/fdl/libfreedreno_layout.a',
    'src/freedreno/common/libfreedreno_common.a',
    'src/util/libmesa_util.a',
    'src/util/libmesa_util_sse41.a',
    'src/util/blake3/libblake3.a',
    'src/c11/impl/libmesa_util_c11.a',
)
CORE_SOURCES = (
    'src/pm4.cpp', 'src/gpu.cpp', 'src/command.cpp', 'src/compute.cpp',
    'src/texture.cpp', 'src/render.cpp', 'src/link.cpp', 'src/compiler.cpp',
    'src/metallib.cpp', 'src/c_api.cpp', 'src/boot_args.cpp',
)
TARGET = 'arm64e-apple-macos27.0'


def run(cmd, *, cwd=None, env=None, capture=False, check=True):
    printable = ' '.join(str(x) for x in cmd)
    print(f'+ {printable}', flush=True)
    kwargs = dict(cwd=str(cwd) if cwd else None, env=env, check=check)
    if capture:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    result = subprocess.run([str(x) for x in cmd], **kwargs)
    if capture:
        if result.returncode and result.stderr:
            print(result.stderr, file=sys.stderr)
        return result
    return result


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def tree_digest(*paths):
    digest = hashlib.sha256()
    for root in paths:
        root = Path(root)
        if root.is_file():
            digest.update(str(root.name).encode())
            digest.update(root.read_bytes())
        elif root.is_dir():
            for path in sorted(p for p in root.rglob('*') if p.is_file()):
                digest.update(str(path.relative_to(root)).encode())
                digest.update(path.read_bytes())
        else:
            raise FileNotFoundError(root)
    return digest.hexdigest()


def ensure_hakios(source):
    plugin = source / 'components/metal/plugin'
    stamp = source / '.hakios-commit'
    if stamp.is_file() and stamp.read_text().strip() == HAKIOS_COMMIT and plugin.is_dir():
        return
    if source.exists():
        print(f'refreshing HakiOS source at {source}', flush=True)
        shutil.rmtree(source)
    source.mkdir(parents=True)
    run(['git', 'init', '-q', source])
    run(['git', '-C', source, 'remote', 'add', 'origin', HAKIOS_REPOSITORY])
    run(['git', '-C', source, 'sparse-checkout', 'init', '--cone'])
    run(['git', '-C', source, 'sparse-checkout', 'set', 'components/metal', 'components/wallpaper', 'drivers/iokit'])
    run(['git', '-C', source, 'fetch', '-q', '--depth', '1', '--filter=blob:none', 'origin', HAKIOS_BRANCH])
    run(['git', '-C', source, 'checkout', '-q', 'FETCH_HEAD'])
    got = run(['git', '-C', source, 'rev-parse', 'HEAD'], capture=True).stdout.strip()
    if got != HAKIOS_COMMIT:
        raise SystemExit(f'HakiOS {HAKIOS_BRANCH} is at {got}; this builder pins {HAKIOS_COMMIT}. '
                         'Update HAKIOS_COMMIT after reviewing the new commit.')
    stamp.write_text(HAKIOS_COMMIT + '\n')
    print(f'HakiOS source {got} ready', flush=True)


def ensure_mesa_download(cache):
    tarball = cache / f'mesa-{MESA_VERSION}.tar.xz'
    if tarball.is_file() and sha256_file(tarball) == MESA_TARBALL_SHA256:
        return tarball
    tarball.unlink(missing_ok=True)
    run(['curl', '-fL', '--retry', '5', '--retry-delay', '2', '--retry-all-errors', MESA_URL, '-o', tarball])
    actual = sha256_file(tarball)
    if actual != MESA_TARBALL_SHA256:
        raise SystemExit(f'Mesa tarball SHA-256 mismatch: {actual}')
    return tarball


def ensure_mesa_source(source, cache, mesa_root):
    tools = source / 'components/metal/plugin/tools/mesa'
    missing = [name for name in MESA_PATCHES if not (tools / name).is_file()]
    if missing:
        raise SystemExit('HakiOS source lacks Mesa patches: ' + ', '.join(missing))
    for directory in ('air', 'hakios-drm'):
        if not (tools / directory).is_dir():
            raise SystemExit(f'HakiOS source lacks {tools / directory}')
    stamp = hashlib.sha256()
    stamp.update(HAKIOS_COMMIT.encode())
    stamp.update(tree_digest(*(tools / name for name in MESA_PATCHES)).encode())
    stamp.update(tree_digest(tools / 'air').encode())
    stamp.update(tree_digest(tools / 'hakios-drm').encode())
    stamp = stamp.hexdigest()
    dst = mesa_root / f'mesa-{MESA_VERSION}'
    stamp_file = dst / '.hackios-mesa-stamp'
    if stamp_file.is_file() and stamp_file.read_text().strip() == stamp:
        return dst
    if dst.exists():
        shutil.rmtree(dst)
    tarball = ensure_mesa_download(cache)
    print(f'extracting Mesa {MESA_VERSION}', flush=True)
    with tarfile.open(tarball, 'r:xz') as archive:
        archive.extractall(mesa_root, filter='data')
    if not dst.is_dir():
        raise SystemExit(f'Mesa tarball did not produce {dst}')
    for name in MESA_PATCHES:
        with open(tools / name, 'rb') as patch:
            result = subprocess.run(['patch', '-p1', '-s', '--no-backup-if-mismatch'], cwd=dst, stdin=patch,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode:
            raise SystemExit(f'{name} failed:\n{result.stdout}')
        print(f'  applied Mesa patch {name}', flush=True)
    for directory in ('air', 'hakios-drm'):
        target = dst / 'src' / ('compiler/air' if directory == 'air' else 'hakios-drm')
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(tools / directory, target)
    stamp_file.write_text(stamp + '\n')
    return dst


def ensure_venv(cache):
    venv = cache / 'venv'
    stamp = venv / '.hackios-packages'
    packages = 'meson ninja mako pyyaml packaging\n'
    if not (venv / 'bin/python').exists():
        run([sys.executable, '-m', 'venv', venv])
    if not stamp.is_file() or stamp.read_text() != packages:
        run([venv / 'bin/python', '-m', 'pip', 'install', '-q', '--disable-pip-version-check',
             '--upgrade', 'pip'])
        run([venv / 'bin/python', '-m', 'pip', 'install', '-q', '--disable-pip-version-check',
             'meson', 'ninja', 'mako', 'pyyaml', 'packaging'])
        stamp.write_text(packages)
    return venv


def find_xcode_tool(sdk, name):
    result = run(['xcrun', '--sdk', sdk, '--find', name], capture=True)
    path = result.stdout.strip()
    if result.returncode or not Path(path).is_file():
        raise SystemExit(f'xcrun could not find {name} in {sdk} SDK')
    return path


def write_cross_file(path, sdk_path, env):
    clang = find_xcode_tool('macosx', 'clang')
    clangxx = find_xcode_tool('macosx', 'clang++')
    ar = find_xcode_tool('macosx', 'ar')
    ranlib = find_xcode_tool('macosx', 'ranlib')
    strip = find_xcode_tool('macosx', 'strip')
    content = f'''[binaries]
c = ['{clang}', '-target', '{TARGET}', '-isysroot', '{sdk_path}', '-O2', '-g']
cpp = ['{clangxx}', '-target', '{TARGET}', '-isysroot', '{sdk_path}', '-O2', '-g', '-fuse-cxa-atexit']
objc = ['{clang}', '-target', '{TARGET}', '-isysroot', '{sdk_path}', '-O2', '-g']
ar = '{ar}'
ranlib = '{ranlib}'
strip = '{strip}'
pkg-config = 'false'

[host_machine]
system = 'darwin'
subsystem = 'macos'
cpu_family = 'aarch64'
cpu = 'arm64e'
endian = 'little'

[properties]
needs_exe_wrapper = false
'''
    if path.is_file() and path.read_text() == content:
        return
    path.write_text(content)


def ensure_mesa_build(source, mesa_src, mesa_root, env, jobs):
    sdk = run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], capture=True).stdout.strip()
    if not Path(sdk).is_dir():
        raise SystemExit(f'macOS SDK not found: {sdk!r}')
    cross = mesa_root / 'cross-macos-arm64e.ini'
    write_cross_file(cross, sdk, env)
    build = mesa_root / 'build-arm64e-macos27'
    meson = shutil.which('meson', path=env['PATH'])
    if not meson:
        raise SystemExit('meson is missing from PATH')
    setup_stamp = build / '.hackios-setup-stamp'
    setup_id = hashlib.sha256(cross.read_bytes()).hexdigest()
    if not (build / 'build.ninja').is_file() or not setup_stamp.is_file() or setup_stamp.read_text().strip() != setup_id:
        if build.exists():
            shutil.rmtree(build)
        options = [
            '--cross-file', str(cross), '--wrap-mode=nofallback', '--prefix=/hakios', '--libdir=lib',
            '--buildtype=release', '-Db_ndebug=true',
            '-Dplatforms=', '-Dgallium-drivers=softpipe,freedreno', '-Dfreedreno-kmds=msm',
            '-Dvulkan-drivers=', '-Dglx=disabled', '-Degl=disabled', '-Dgbm=disabled', '-Dosmesa=true',
            '-Dllvm=disabled', '-Dshared-glapi=enabled', '-Dgles1=disabled', '-Dgles2=enabled', '-Dopengl=true',
            '-Dzstd=disabled', '-Dxmlconfig=disabled', '-Dexpat=disabled', '-Dshader-cache=disabled',
            '-Dvalgrind=disabled', '-Dlibunwind=disabled', '-Dglvnd=disabled', '-Dvideo-codecs=', '-Dtools=',
            '-Dgallium-vdpau=disabled', '-Dgallium-va=disabled', '-Dgallium-xa=disabled',
            '-Dlmsensors=disabled', '-Dbuild-tests=false',
        ]
        run([meson, 'setup', build, mesa_src, *options], env=env)
        setup_stamp.write_text(setup_id + '\n')
    ninja = shutil.which('ninja', path=env['PATH'])
    if not ninja:
        raise SystemExit('ninja is missing from PATH')
    run([ninja, '-C', build, '-j', str(jobs), *MESA_ARCHIVES], env=env)
    for name in MESA_ARCHIVES:
        archive = build / name
        if not archive.is_file() or not archive.stat().st_size:
            raise SystemExit(f'Mesa archive missing after build: {archive}')
    return build


def find_llvm_as(env):
    candidates = [
        '/opt/homebrew/opt/llvm/bin/llvm-as',
        '/usr/local/opt/llvm/bin/llvm-as',
    ]
    found = shutil.which('llvm-as', path=env.get('PATH'))
    if found:
        candidates.append(found)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise SystemExit('llvm-as is required for HakiOS ycbcr kernels (brew install llvm)')


def add_tool_prefixes(env):
    # Mesa 25 needs GNU bison 3.7+; macOS still ships 2.3.  Homebrew installs
    # bison and llvm keg-only, so both must be added explicitly.
    for prefix in ('/opt/homebrew/opt/bison', '/usr/local/opt/bison'):
        if (Path(prefix) / 'bin/bison').is_file():
            env['PATH'] = str(Path(prefix) / 'bin') + os.pathsep + env.get('PATH', '')
            break
    return env


def prepare_work(source, work, overlay, original_transport):
    if work.exists():
        shutil.rmtree(work)
    (work / 'components/metal').mkdir(parents=True)
    shutil.copytree(source / 'components/metal/plugin', work / 'components/metal/plugin',
                    ignore=shutil.ignore_patterns('out', '__pycache__'))
    shutil.copytree(source / 'components/wallpaper', work / 'components/wallpaper')
    drv = source / 'drivers/iokit'
    if drv.is_dir():
        shutil.copytree(drv, work / 'drivers/iokit')
    plugin = work / 'components/metal/plugin'
    if original_transport:
        print('using HakiOS original transport (build verification only)', flush=True)
    else:
        transport = overlay or (ROOT / 'patches/hackios/iokit_transport.cpp')
        if not transport.is_file():
            raise SystemExit(f'NativeAdreno transport overlay is missing: {transport}')
        shutil.copyfile(transport, plugin / 'src/iokit_transport.cpp')
        print(f'overlaid {transport} -> src/iokit_transport.cpp ({sha256_file(transport)[:16]})', flush=True)
    # HakiOS' iPadOS plugin deliberately exposes its Metal device only to
    # backboardd and selected processes (a boot-arg metal_all=1 overrides the
    # list).  macOS' WindowServer and desktop clients are named differently.
    # Match the previous m2v plugin's availability and give every Metal client
    # the device; otherwise WindowServer returns nil before even opening
    # AGXAccelerator and Metal aborts after its 30-second discovery timeout.
    ca = plugin / 'plugin/HakiosMetalCA.m'
    ca_text = ca.read_text()
    gate = 'if (strstr(args, "metal_all=1") != NULL) {'
    if ca_text.count(gate) != 1:
        raise SystemExit(f'HakiOS Metal device gate not found exactly once in {ca}')
    ca.write_text(ca_text.replace(
        gate,
        'if (true) {  /* nabu macOS: expose the device to WindowServer and every Metal client, as m2v did */'))
    print('patched HakiOS Metal device gate: all processes receive HakiosMetalDevice', flush=True)
    return plugin


def build_plugin(plugin, mesa_build, venv, env, jobs):
    sdk = run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], capture=True).stdout.strip()
    clang = find_xcode_tool('macosx', 'clang')
    clangxx = find_xcode_tool('macosx', 'clang++')
    ar = find_xcode_tool('macosx', 'ar')
    llvm_as = find_llvm_as(env)
    # Kept outside the copied source tree.
    wrapper = plugin.parents[2] / 'clangxx-arm64e-macos27'
    wrapper.write_text('#!/bin/sh\n'
                       f'exec "{clangxx}" -target {TARGET} -isysroot "{sdk}" '
                       f'-I"{ROOT / "patches/hackios"}" '
                       '-DHAKIOS_METAL_IOKIT=1 -fuse-cxa-atexit "$@"\n')
    wrapper.chmod(0o755)
    build_env = dict(env)
    build_env['LLVM_AS'] = llvm_as
    common = [
        'make', '-C', plugin,
        f'IOS_CXX={wrapper}',
        'IOS_ARCH=arm64e',
        f'SDK={sdk}',
        'MESA=1',
        f'MESA_HOST={mesa_build.parent}',
        f'MESA_SRC={mesa_build.parent / ("mesa-" + MESA_VERSION)}',
        f'MESA_BUILD={mesa_build}',
        f'IOS_MESA_ROOT={mesa_build.parent}',
        f'IOS_MESA_SRC={mesa_build.parent / ("mesa-" + MESA_VERSION)}',
        f'IOS_MESA_BUILD={mesa_build}',
        f'IOS_AR={ar} rcs',
        f'LLVM_AS={llvm_as}',
    ]
    # The HakiOS Makefile's ios library target and the generated YCbCr AIR header.
    run([*common, '-j', str(jobs), 'out/ios/libhakios-metal.a', 'out/gen/ycbcr_bc.h'], env=build_env)
    library = plugin / 'out/ios/libhakios-metal.a'
    if not library.is_file() or not (plugin / 'out/gen/ycbcr_bc.h').is_file():
        raise SystemExit('HakiOS plugin library or YCbCr header was not built')
    return library, clang, clangxx, sdk


def link_bundle(plugin, library, mesa_build, output, env, clang, sdk):
    if output.exists():
        shutil.rmtree(output)
    bundle = output / 'NativeAdrenoMetal.bundle'
    contents = bundle / 'Contents'
    code = contents / 'MacOS'
    resources = contents / 'Resources'
    code.mkdir(parents=True)
    resources.mkdir(parents=True, exist_ok=True)
    exe = code / 'NativeAdrenoMetal'
    mesa_libs = [mesa_build / name for name in MESA_ARCHIVES]
    flags = [
        clang, '-target', TARGET, '-isysroot', sdk, '-O2', '-bundle',
        '-I', plugin / 'include', '-I', plugin / 'plugin', '-I', plugin / 'out/gen',
        plugin / 'plugin/HakiosMetalCA.m', plugin / 'plugin/ca_paths.c',
        library, *mesa_libs,
        '-lz', '-lm', '-lobjc', '-lc++',
        '-framework', 'Foundation', '-framework', 'IOKit', '-framework', 'IOSurface', '-framework', 'Metal',
        '-Wl,-U,_native_bridge_metal_open',
        '-Wl,-U,_native_bridge_metal_first_problem',
        '-Wl,-U,_native_bridge_metal_status',
        '-Wl,-U,_native_bridge_metal_formats',
        '-Wl,-U,_native_bridge_metal_variant_hook',
        '-o', exe,
    ]
    run(flags, env=env)
    plist = dict(
        CFBundleIdentifier='org.hakios.metal.NativeAdrenoMetal',
        CFBundleName='NativeAdrenoMetal',
        CFBundleExecutable='NativeAdrenoMetal',
        CFBundlePackageType='BNDL',
        CFBundleVersion='1',
        CFBundleShortVersionString='1',
        CFBundleInfoDictionaryVersion='6.0',
        CFBundleSupportedPlatforms=['MacOSX'],
        LSMinimumSystemVersion='27.0',
        NSPrincipalClass='HakiosMetalDevice',
    )
    (contents / 'Info.plist').write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML))
    (resources / 'hackios-build.json').write_text(
        '{\n'
        f'  "transport": "{"original-hakios" if os.environ.get("HACKIOS_ORIGINAL_TRANSPORT") else "nativeadreno-abi-v2"}",\n'
        f'  "hakiOS_commit": "{HAKIOS_COMMIT}",\n'
        f'  "mesa_version": "{MESA_VERSION}",\n'
        f'  "target": "{TARGET}"\n'
        '}\n')
    run(['codesign', '--force', '--sign', '-', '--pagesize', '4096',
         '--identifier', 'org.hakios.metal.NativeAdrenoMetal', bundle], env=env)
    run(['codesign', '--verify', '--strict', bundle], env=env)
    detail = run(['codesign', '--display', '--verbose=4', bundle], env=env, capture=True).stderr
    cdhash = re.search(r'^CDHash=([a-f0-9]{40})$', detail, re.M)
    if not cdhash:
        raise SystemExit('codesign did not report a CDHash')
    if not re.search(r'^Page size=4096$', detail, re.M):
        raise SystemExit('the plugin signature does not use 4096-byte pages')
    header = exe.read_bytes()[:16]
    magic, cputype, subtype = int.from_bytes(header[0:4], 'little'), int.from_bytes(header[4:8], 'little'), int.from_bytes(header[8:12], 'little')
    if (magic, cputype, subtype & 0xffffff) != (0xfeedfacf, 0x100000c, 2):
        raise SystemExit('the plugin is not an arm64e Mach-O executable')
    (output / 'build.json').write_text(
        '{\n'
        f'  "hakiOS_commit": "{HAKIOS_COMMIT}",\n'
        f'  "mesa_version": "{MESA_VERSION}",\n'
        f'  "target": "{TARGET}",\n'
        f'  "cdhash": "{cdhash[1]}",\n'
        f'  "executable_sha256": "{sha256_file(exe)}"\n'
        '}\n')
    print(f'PASS: HakiOS native Metal bundle: {bundle}', flush=True)
    print(f'      executable: {exe.stat().st_size} bytes; cdhash={cdhash[1]}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / '.cache/hackios/source')
    parser.add_argument('--mesa-root', type=Path, default=ROOT / '.cache/hackios/mesa')
    parser.add_argument('--version-root', type=Path, default=ROOT / '.cache/hackios')
    parser.add_argument('--out', type=Path, default=ROOT / 'build/hackios-metal-macos27')
    parser.add_argument('--transport-overlay', type=Path,
                        help='NativeAdreno ABI v2 transport source (default: patches/hackios/iokit_transport.cpp)')
    parser.add_argument('--original-transport', action='store_true',
                        help='build with HakiOS HakiosGPU transport only to verify the toolchain')
    parser.add_argument('--jobs', type=int, default=min(os.cpu_count() or 4, 8))
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.mesa_root = args.mesa_root.resolve()
    args.version_root = args.version_root.resolve()
    args.out = args.out.resolve()
    if args.original_transport:
        os.environ['HACKIOS_ORIGINAL_TRANSPORT'] = '1'
    # The kernel's ABI header is the source of truth.  When the device tree is
    # present (the normal private payload build), fail before compiling if the
    # copy used by the userland transport has drifted.
    abi = ROOT / 'patches/hackios/NativeAdrenoABI.h'
    device_abi = ROOT / 'device/gpu/upstream/Adreno6xx/NativeAdrenoABI.h'
    if not abi.is_file():
        raise SystemExit(f'missing transport ABI header: {abi}')
    if device_abi.is_file() and abi.read_bytes() != device_abi.read_bytes():
        raise SystemExit('patches/hackios/NativeAdrenoABI.h differs from the device kernel ABI header')
    args.source.mkdir(parents=True, exist_ok=True)
    args.mesa_root.mkdir(parents=True, exist_ok=True)
    args.version_root.mkdir(parents=True, exist_ok=True)
    ensure_hakios(args.source)
    venv = ensure_venv(args.version_root)
    env = dict(os.environ)
    env['PATH'] = str(venv / 'bin') + os.pathsep + env.get('PATH', '')
    add_tool_prefixes(env)
    mesa_src = ensure_mesa_source(args.source, args.version_root, args.mesa_root)
    mesa_build = ensure_mesa_build(args.source, mesa_src, args.mesa_root, env, args.jobs)
    work = ROOT / 'build/hackios-metal-work'
    plugin = prepare_work(args.source, work, args.transport_overlay, args.original_transport)
    library, clang, _, sdk = build_plugin(plugin, mesa_build, venv, env, args.jobs)
    link_bundle(plugin, library, mesa_build, args.out, env, clang, sdk)


if __name__ == '__main__':
    main()
