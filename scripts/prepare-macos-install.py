#!/usr/bin/env python3
"""Prepare a fresh macOS Data seed and signed root windows for sheng packaging."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

DEVICE = Path(__file__).resolve().parents[1]
ROOT = (DEVICE / tomllib.loads((DEVICE / 'board.toml').read_text())['package']['unixnu']).resolve()
sys.path.insert(0, str(ROOT / 'scripts'))
from unixnu.cli import parser as cli_parser, prepare
from unixnu.config import Context
from unixnu.ipsw import Ipsw
from unixnu.userdata import disk_blocks, image_size


def pin_locked_git_sources():
    """Materialise branch-pinned git sources at the commit the lock names.

    tools/source-lock.json pins a source by a branch ref and by the commit that ref pointed at
    when the lock was written. tools/fetch-sources.py clones the ref and then requires HEAD to
    equal the locked commit, so the fetch fails as soon as upstream advances the branch. Check
    the locked commit out here; fetch-sources.py then only has to verify it.

    The clone must materialise the working tree (no --no-checkout): fetch-sources.py runs
    `git diff --name-only HEAD -- <paths>` and rejects any imported source it considers modified,
    and with an empty working tree every file is reported as modified.
    """
    import shutil
    deps = DEVICE / 'drivers/Ath12kWifi/deps'
    lock = json.loads((DEVICE / 'drivers/Ath12kWifi/tools/source-lock.json').read_text())

    def head(directory):
        result = subprocess.run(['git', '-C', str(directory), 'rev-parse', 'HEAD'],
                                capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else ''

    for name in ('linux', 'freebsd'):
        source = lock[name]
        directory = deps / name
        if directory.is_dir():
            if head(directory) == source['commit']:
                continue
            print(f'== {name} is not at the locked commit; re-fetching', flush=True)
            shutil.rmtree(directory)
        deps.mkdir(parents=True, exist_ok=True)
        print(f'== pin {name} at {source["commit"]}', flush=True)
        subprocess.run(['git', 'clone', '--depth', '1', '--filter=blob:none', '--sparse',
                        '--branch', source['ref'], source['url'], str(directory)], check=True)
        if head(directory) != source['commit']:
            # The ref moved after the lock was written: take the locked revision itself.
            print(f'   {source["ref"]} no longer points at the locked commit; fetching it',
                  flush=True)
            subprocess.run(['git', '-C', str(directory), 'fetch', '--depth', '1', 'origin',
                            source['commit']], check=True)
            subprocess.run(['git', '-C', str(directory), 'checkout', '--detach', 'FETCH_HEAD'],
                           check=True)
            subprocess.run(['git', '-C', str(directory), 'sparse-checkout', 'reapply'],
                           check=True)
        if head(directory) != source['commit']:
            raise SystemExit(f'{name}: cannot materialise the locked commit {source["commit"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reuse-policies', action='store_true', help='use the selected profile\'s signed root headers and public key')
    args = parser.parse_args()
    subprocess.run([sys.executable, str(DEVICE / 'scripts/extract-files.py'),
                    '--device', str(DEVICE)], check=True)
    pin_locked_git_sources()
    subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] /
                                      'drivers/Ath12kWifi/tools/fetch-sources.py')], check=True)
    ctx = Context(cli_parser().parse_args(['build', 'kernel', '-D', str(Path(__file__).resolve().parents[1]),
                                      '--os', 'macos-27']))
    prepare(ctx, ['kernel'])
    source = Ipsw(ctx)
    runtime = ctx.work / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    seed = Path(ctx.args.data_ramdisk).expanduser().resolve() if ctx.args.data_ramdisk else runtime / 'data.dbr'
    if ctx.args.data_ramdisk and not seed.is_file():
        raise SystemExit(f'Preserved Data seed not found: {seed}')
    if not seed.exists():
        password = os.environ.get('UNIXNU_LAB_PASSWORD', '')
        if not password or '\0' in password:
            raise SystemExit('Set UNIXNU_LAB_PASSWORD to create the macOS administrator account')
        subprocess.run(['sudo', sys.executable, str(ROOT / 'scripts/make-macos-data-seed.py'),
                        str(source.disk_image('OS')), str(seed), '--gib',
                        str(ctx.board['payload']['runtime']['data_gib']), '--skip-setup',
                        '--user-stdin', '--auto-login'],
                       input=json.dumps({'name': 'unixnu', 'password': password}).encode(), check=True)
        subprocess.run(['sudo', 'chown', str(os.getuid()), str(seed)], check=True)
    policies = ctx.device / 'scripts/policies' / ctx.work.parent.name
    if args.reuse_policies:
        if any(not (policies / window['name'] / name).is_file()
               for window in ctx.board['userdata']['windows']
               for name in ('manifest.header.bin', 'trusted-key.bin', 'verification.json')):
            raise SystemExit('Import the selected boot image policies with scripts/import-root-policies.py before reusing them')
        print('Reusing the selected profile signed root policy inputs.')
        return
    for window in ctx.board['userdata']['windows']:
        name = window['name']
        image = source.disk_image(window['component'])
        raw = runtime / f'{name}.raw'
        size = image_size(image)
        try:
            with raw.open('wb') as output:
                for block in disk_blocks(image, size):
                    output.write(block)
            volume = ctx.board['root'][name.lower() + '_volume_uuid']
            subprocess.run([sys.executable, str(ROOT / 'scripts/make-root-policies.py'),
                            '--tree', str(ctx.tree), '--output', str(policies),
                            '--window', f'{name}={raw}:{volume}'], check=True)
        finally:
            raw.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
