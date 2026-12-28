#!/usr/bin/env python3
"""Eksplicitan WIS build → verifikacija → potpisivanje → atomarna lokalna objava."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ISO_ROOT = Path(__file__).resolve().parents[1]
ROOT = ISO_ROOT.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from wis_release_lib import ReleaseError, is_valid_vm_record, publish_release, safe_name, sha256, verify_release


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], text=True).strip()


def prepare_bundle(build_dir, bundle, commit, skip_network_drivers=False):
    receipt = json.loads((build_dir / 'build-attestation.json').read_text(encoding='utf-8-sig'))
    if receipt.get('source_commit') != commit or receipt.get('windows_powershell') != '5.1':
        raise ReleaseError('Build potvrda ne odgovara commit-u ili Windows PowerShell 5.1.')
    if receipt.get('validation') != 'passed':
        raise ReleaseError('Windows build/status/parse provere nisu prošle.')
    versions = json.loads((ROOT / 'version.json').read_text())
    if 'components' in versions:
        expected = {name: versions['components'][name]['version'] for name in ('iso', 'launcher', 'ui')}
        if receipt.get('version') != versions['version'] or receipt.get('component_versions') != expected:
            raise ReleaseError('Build potvrda ne odgovara verziji WIS paketa i podsistema.')
    for name in ('WIS.UI.exe', 'WIS.Launcher.exe'):
        source = build_dir / name
        if receipt.get('files', {}).get(name) != sha256(source):
            raise ReleaseError('Build artefakt ne odgovara potvrdi: ' + name)
        dest = bundle / ('Skripte/WIS.UI/' + name if name == 'WIS.UI.exe' else name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        if name == 'WIS.UI.exe':
            shutil.copy2(source, bundle / name)
    for name, targets in (
        ('WIS.HwTest.exe', ('WIS.HwTest.exe', 'Skripte/WIS.UI/WIS.HwTest.exe')),
        ('WIS-AutopilotAuditor.exe', ('WIS-AutopilotAuditor.exe', 'Skripte/WIS-AutopilotAuditor.exe')),
    ):
        source = build_dir / name
        if not source.is_file():
            continue
        if name in receipt.get('files', {}) and receipt['files'][name] != sha256(source):
            raise ReleaseError('Build artefakt ne odgovara potvrdi: ' + name)
        for rel_target in targets:
            dest = bundle / rel_target
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    for folder, pattern in (('Skripte/Modules', '*'), ('Skripte/Phases', '*.ps1')):
        for source in sorted((ROOT / 'UI' / folder).glob(pattern)):
            if source.suffix not in ('.ps1', '.psm1'):
                continue
            dest = bundle / source.relative_to(ROOT / 'UI')
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    for name in ('FirstLogon.cmd', 'FirstLogon.ps1', 'SetupComplete.cmd', 'SetupComplete.ps1', 'Provera_autopilota.ps1', 'version.json'):
        shutil.copy2((ROOT if name == 'version.json' else ISO_ROOT) / name, bundle / name)
    shutil.copy2(ISO_ROOT / 'Provera_autopilota.ps1', bundle / 'Skripte/Provera_autopilota.ps1')
    # Zadrži mrežni bootstrap na novom medijumu; svaki resurs je zaključan u Git-u.
    # Na CI runnerima bez gitignored Drivers/Net foldera dozvoljeno je eksplicitno preskakanje
    # (--skip-network-drivers), jer su drajveri već ugrađeni u ISO i nisu obavezni za OTA payload.
    if not skip_network_drivers:
        resources = json.loads((ISO_ROOT / 'resources/network-drivers.json').read_text())
        source_dir = ISO_ROOT / resources['source']
        for name, expected in resources['files'].items():
            source = source_dir / safe_name(name)
            if source.is_symlink() or sha256(source) != expected:
                raise ReleaseError('Mrežni resurs ne odgovara resource lock-u: ' + name)
            dest = bundle / 'Drivers/Net' / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    # Build potvrda je deo potpisanog sadržaja. Servisne tajne nisu payload.
    shutil.copy2(build_dir / 'build-attestation.json', bundle / 'build-attestation.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    build = sub.add_parser('publish', help='Objavi u lokalnom cache-u; ne povezuje se sa NAS-om.')
    build.add_argument('--build-dir', type=Path, required=True)
    build.add_argument('--cache-dir', type=Path, required=True)
    build.add_argument('--private-key', type=Path, required=True)
    build.add_argument('--vm-report', type=Path, required=False,
                       help='PASS zapis namenske Windows VM za isti source commit.')
    build.add_argument('--skip-vm-validation', action='store_true',
                       help='Eksplicitno preskače VM validaciju (zapisuje WAIVED_BY_OPERATOR sa restart_verified=false i anti_leak_verified=false; ručna provera na uređaju).')
    build.add_argument('--skip-network-drivers', action='store_true',
                       help='Preskače pakovanje gitignored Drivers/Net drajvera (namenjeno za CI OTA release gde su drajveri već u ISO slici).')
    build.add_argument('--channel', choices=('production', 'staging'), default='production',
                       help='Kanal izdanja (production koristi v2/prod ključ, staging v3/staging ključ).')
    build.add_argument('--waive-reason',
                       default='Preskočena VM validacija po eksplicitnom zahtevu operatera; ručno testiranje na fizičkom uređaju.',
                       help='Razlog za preskakanje VM validacije kada je zadat --skip-vm-validation.')
    verify = sub.add_parser('verify')
    verify.add_argument('--release-dir', type=Path, required=True)
    verify.add_argument('--channel', choices=('production', 'staging'), default='production',
                        help='Očekivani kanal izdanja pri verifikaciji.')
    verify.add_argument('--public-key', type=Path, default=None,
                        help='Opciona putanja do javnog RSA XML ključa.')
    args = parser.parse_args()
    default_pub = (ROOT / 'Launcher/trusted_public_key.staging.xml'
                   if args.channel == 'staging'
                   else ROOT / 'Launcher/trusted_public_key.xml')
    public_key = getattr(args, 'public_key', None) or default_pub
    if args.command == 'verify':
        meta = verify_release(args.release_dir / 'wis-payload.zip', args.release_dir / 'payload_meta.json',
                              public_key, expected_channel=args.channel)
    else:
        if git('status', '--porcelain'):
            raise ReleaseError('Objava zahteva čist Git commit; prvo sačuvajte izmene.')
        if bool(args.vm_report) == bool(args.skip_vm_validation):
            raise ReleaseError('Navedite ili --vm-report ili --skip-vm-validation.')
        key = args.private_key.expanduser().resolve()
        if key.is_relative_to(ROOT):
            raise ReleaseError('Privatni ključ ne sme biti u repozitorijumu.')
        commit = git('rev-parse', 'HEAD')
        vm_waived_data = None
        if args.skip_vm_validation:
            reason = (args.waive_reason or '').strip()
            if not reason:
                raise ReleaseError('Razlog za preskakanje VM validacije ne sme biti prazan.')
            vm_waived_data = {
                'source_commit': commit,
                'status': 'WAIVED_BY_OPERATOR',
                'operator_confirmed': True,
                'restart_verified': False,
                'anti_leak_verified': False,
                'reason': reason,
            }
        else:
            vm = json.loads(args.vm_report.read_text(encoding='utf-8-sig'))
            if not is_valid_vm_record(vm, commit):
                raise ReleaseError('VM restart/cleanup provera nije potvrđena za ovaj commit.')
        versions = json.loads((ROOT / 'version.json').read_text())
        version = versions['version']
        with tempfile.TemporaryDirectory(prefix='wis-bundle-') as d:
            bundle = Path(d)
            prepare_bundle(args.build_dir.resolve(), bundle, commit,
                           skip_network_drivers=args.skip_network_drivers)
            if vm_waived_data is not None:
                (bundle / 'vm-validation.json').write_text(
                    json.dumps(vm_waived_data, indent=2, ensure_ascii=False) + '\n',
                    encoding='utf-8',
                )
            else:
                shutil.copy2(args.vm_report, bundle / 'vm-validation.json')
            meta = publish_release(bundle, args.cache_dir, version, commit, key, public_key,
                                   min_launcher_version=versions['compatibility']['min_launcher_version'],
                                   channel=args.channel)
    print(json.dumps({k: meta[k] for k in ('version', 'release_id', 'source_commit', 'sha256') if k in meta}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, OSError, ValueError, subprocess.CalledProcessError) as e:
        print('[FAIL] ' + str(e), file=sys.stderr)
        sys.exit(1)
