"""Build potvrda, OEM priprema i v2/v3 kanalna izolacija bez ServiceHub zavisnosti."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ISO' / 'Skripte'))
from wis_release_lib import (
    NEW_REQUIRED_COMPONENTS,
    REQUIRED_310_COMPONENTS,
    ReleaseError,
    canonical,
    publish_release,
    sha256,
    verify_release,
)


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'ISO' / 'Skripte' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_rsa_pair(base, prefix='test'):
    base = Path(base)
    key = base / (prefix + '-private.pem')
    public = base / (prefix + '-public.xml')
    if not key.exists():
        subprocess.run(
            ['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', str(key)],
            check=True,
            capture_output=True,
        )
        key.chmod(0o600)
        modulus = subprocess.check_output(
            ['openssl', 'rsa', '-in', str(key), '-noout', '-modulus'],
            stderr=subprocess.DEVNULL,
        ).decode().strip().split('=', 1)[1]
        public.write_text(
            '<RSAKeyValue><Modulus>%s</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>'
            % base64.b64encode(bytes.fromhex(modulus)).decode(),
            encoding='utf-8',
        )
    return key, public


def update_receipt(bundle, commit, version):
    files = {}
    for name in ('WIS.UI.exe', 'WIS.Launcher.exe', 'HidSharp.dll', 'LibreHardwareMonitorLib.dll'):
        path = bundle / (name if name == 'WIS.Launcher.exe' else 'Skripte/WIS.UI/' + name)
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (bundle / 'build-attestation.json').write_text(
        json.dumps(dict(source_commit=commit, version=version, windows_powershell='5.1', validation='passed', files=files)),
        encoding='utf-8',
    )
    (bundle / 'vm-validation.json').write_text(
        json.dumps(dict(source_commit=commit, status='PASS', restart_verified=True, anti_leak_verified=True)),
        encoding='utf-8',
    )


def make_release(base, commit='a' * 40, version='2.17.0'):
    base = Path(base)
    key, public = make_rsa_pair(base, 'test')
    bundle = base / 'bundle'
    bundle.mkdir(exist_ok=True)
    for name in NEW_REQUIRED_COMPONENTS:
        p = bundle / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_bytes(('fixture: ' + name).encode())
    update_receipt(bundle, commit, version)
    cache = base / 'cache'
    meta = publish_release(bundle, cache, version, commit, key, public)
    return cache, key, public, bundle, meta


class ReleasePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        self.root = self.workspace / 'ISO'
        self.root.mkdir()
        self.cache, self.key, self.public, self.bundle, _ = make_release(self.root)
        self.staging_key, self.staging_public = make_rsa_pair(self.workspace, 'staging')
        public_dest = self.workspace / 'Launcher/trusted_public_key.xml'
        public_dest.parent.mkdir(parents=True)
        shutil.copy2(self.public, public_dest)
        templates = self.root / 'media/oem/Setup/Scripts'
        templates.mkdir(parents=True)
        (templates / 'SetupComplete.cmd').write_text('@echo off\n', encoding='utf-8')
        (self.bundle / 'WIS.Launcher.exe').write_bytes(b'fixture launcher')
        (self.root / '.gitignore').write_text(
            'cache/\nbundle/\n*.pem\ntest-public.xml\nartifacts/\nsources/\n.wis-media-attestation.json\nWIS.Launcher.exe\n',
            encoding='utf-8',
        )
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        for k, v in [('user.name', 'Test'), ('user.email', 'test@localhost')]:
            subprocess.run(['git', '-C', str(self.root), 'config', k, v], check=True)
        subprocess.run(['git', '-C', str(self.root), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.root), 'commit', '-qm', 'fixture'], check=True)
        self.commit = subprocess.check_output(['git', '-C', str(self.root), 'rev-parse', 'HEAD'], text=True).strip()
        update_receipt(self.bundle, self.commit, '2.17.0')
        self.meta = publish_release(self.bundle, self.cache, '2.17.0', self.commit, self.key, self.public)
        self.release_dir = self.cache / 'releases' / self.meta['release_id']
        self.media = load_script('Prepare-WISMedia')
        self.release = load_script('Release-WIS')

    def tearDown(self):
        self.temp.cleanup()

    def _make_v310_bundle(self, folder_name, version='3.6.0'):
        bundle = self.workspace / folder_name
        bundle.mkdir(exist_ok=True)
        for name in REQUIRED_310_COMPONENTS:
            p = bundle / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(('fixture-' + version + ': ' + name).encode())
        files = {
            'WIS.UI.exe': sha256(bundle / 'Skripte/WIS.UI/WIS.UI.exe'),
            'WIS.Launcher.exe': sha256(bundle / 'WIS.Launcher.exe'),
        }
        (bundle / 'build-attestation.json').write_text(json.dumps(dict(
            source_commit=self.commit,
            version=version,
            windows_powershell='5.1',
            validation='passed',
            files=files,
        )), encoding='utf-8')
        (bundle / 'vm-validation.json').write_text(json.dumps(dict(
            source_commit=self.commit,
            status='PASS',
            restart_verified=True,
            anti_leak_verified=True,
        )), encoding='utf-8')
        return bundle

    def test_oem_preparation_and_modified_component_gate(self):
        self.media.prepare_media(self.root, self.release_dir)
        self.assertEqual(self.media.verify_media(self.root)['source_commit'], self.commit)
        ui = self.root / 'sources/$OEM$/$1/setup/Skripte/WIS.UI/WIS.UI.exe'
        ui.write_bytes(b'modified')
        with self.assertRaises(ReleaseError):
            self.media.verify_media(self.root)

    def test_unsigned_extra_file_and_forged_attestation_rejected(self):
        self.media.prepare_media(self.root, self.release_dir)
        target = self.root / 'sources/$OEM$/$1/setup'
        (target / 'extra.exe').write_bytes(b'unsigned')
        marker = self.root / '.wis-media-attestation.json'
        info = json.loads(marker.read_text(encoding='utf-8'))
        info['files'] = {}
        marker.write_text(json.dumps(info), encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.media.verify_media(self.root)

    def test_new_commit_or_dirty_source_blocks_media(self):
        self.media.prepare_media(self.root, self.release_dir)
        (self.root / 'new-source.txt').write_text('new source', encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.media.verify_media(self.root)

    def test_old_setup_script_and_secret_are_not_carried_forward(self):
        scripts = self.root / 'sources/$OEM$/$$/Setup/Scripts'
        scripts.mkdir(parents=True)
        (scripts / 'old.ps1').write_text('old code', encoding='utf-8')
        (scripts / 'Wifi-Servis.ini').write_text('fixture only', encoding='utf-8')
        self.media.prepare_media(self.root, self.release_dir)
        self.assertFalse((scripts / 'old.ps1').exists())
        self.assertFalse((scripts / 'Wifi-Servis.ini').exists())
        (scripts / 'new-unsigned.ps1').write_text('unexpected', encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.media.verify_media(self.root)

    def test_symlink_media_parent_rejected_before_writing(self):
        outside = self.root / 'artifacts/outside'
        outside.mkdir(parents=True)
        (self.root / 'sources').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ReleaseError):
            self.media.prepare_media(self.root, self.release_dir)
        self.assertFalse((outside / '$OEM$').exists())

    def test_wrong_windows_receipt_rejected_before_packaging(self):
        build = self.root / 'artifacts/windows'
        build.mkdir(parents=True)
        receipt = build / 'build-attestation.json'
        receipt.write_text(json.dumps({'source_commit': 'b' * 40, 'windows_powershell': '5.1', 'validation': 'passed'}), encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.release.prepare_bundle(build, self.bundle, self.commit)
        receipt.write_text(json.dumps({'source_commit': self.commit, 'windows_powershell': '7.6', 'validation': 'passed'}), encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.release.prepare_bundle(build, self.bundle, self.commit)

    def test_missing_or_changed_build_binary_rejected(self):
        build = self.root / 'artifacts/windows'
        build.mkdir(parents=True)
        binary = build / 'WIS.UI.exe'
        binary.write_bytes(b'compiled fixture')
        (build / 'build-attestation.json').write_text(json.dumps({
            'source_commit': self.commit, 'windows_powershell': '5.1',
            'validation': 'passed', 'files': {'WIS.UI.exe': '0' * 64}}), encoding='utf-8')
        with self.assertRaises(ReleaseError):
            self.release.prepare_bundle(build, self.bundle, self.commit)

    def test_three_subsystem_sources_preserve_installed_payload_layout(self):
        build = self.root / 'artifacts/windows'
        build.mkdir(parents=True)
        hashes = {}
        for name in ('WIS.UI.exe', 'WIS.Launcher.exe', 'WIS.HwTest.exe', 'WIS-AutopilotAuditor.exe'):
            binary = build / name
            binary.write_bytes(('built ' + name).encode())
            hashes[name] = sha256(binary)
        (build / 'build-attestation.json').write_text(json.dumps({
            'source_commit': self.commit, 'windows_powershell': '5.1',
            'validation': 'passed', 'files': hashes}), encoding='utf-8')
        for folder, name in [('Modules', 'WIS.Test.psm1'), ('Phases', 'Phase1-Test.ps1')]:
            source = self.workspace / 'UI/Skripte' / folder / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text('# fixture runtime code', encoding='utf-8')
        for name in ('FirstLogon.cmd', 'FirstLogon.ps1', 'SetupComplete.cmd', 'SetupComplete.ps1', 'Provera_autopilota.ps1'):
            (self.root / name).write_text('# fixture bootstrap', encoding='utf-8')
        (self.workspace / 'version.json').write_text('{"version":"3.6.0"}', encoding='utf-8')
        resources = self.root / 'resources/network-drivers.json'
        resources.parent.mkdir()
        resources.write_text('{"source":"Drivers/Net","files":{}}', encoding='utf-8')
        output = self.root / 'assembled'
        output.mkdir()
        with patch.object(self.release, 'ROOT', self.workspace), patch.object(self.release, 'ISO_ROOT', self.root):
            self.release.prepare_bundle(build, output, self.commit)
        for path in [
            'WIS.Launcher.exe', 'Skripte/WIS.UI/WIS.UI.exe',
            'WIS.HwTest.exe', 'Skripte/WIS.UI/WIS.HwTest.exe', 'WIS-AutopilotAuditor.exe',
            'Skripte/Modules/WIS.Test.psm1', 'Skripte/Phases/Phase1-Test.ps1',
            'FirstLogon.cmd', 'SetupComplete.ps1', 'Provera_autopilota.ps1',
            'Skripte/Provera_autopilota.ps1', 'version.json',
        ]:
            self.assertTrue((output / path).is_file(), path)
        self.assertFalse((output / 'UI').exists())
        self.assertFalse((output / 'ISO').exists())

    def test_v310_release_without_winring0_accepted_and_banned_dll_rejected(self):
        bundle310 = self._make_v310_bundle('bundle310', '3.1.0')
        meta = publish_release(bundle310, self.cache, '3.1.0', self.commit, self.key, self.public, min_launcher_version='3.1.0')
        self.assertEqual(meta['version'], '3.1.0')
        bad_dll = bundle310 / 'Skripte/WIS.UI/LibreHardwareMonitorLib.dll'
        bad_dll.write_bytes(b'banned winring0')
        with self.assertRaises(ReleaseError):
            publish_release(bundle310, self.cache, '3.1.0', self.commit, self.key, self.public, min_launcher_version='3.1.0')

    def test_v311_waived_by_operator_accepted_while_not_run_rejected(self):
        bundle311 = self._make_v310_bundle('bundle311', '3.1.1')
        waived_report = {
            'source_commit': self.commit,
            'status': 'WAIVED_BY_OPERATOR',
            'operator_confirmed': True,
            'restart_verified': False,
            'anti_leak_verified': False,
            'reason': 'Ručni test u radionici',
        }
        (bundle311 / 'vm-validation.json').write_text(json.dumps(waived_report, ensure_ascii=False), encoding='utf-8')
        meta = publish_release(bundle311, self.cache, '3.1.1', self.commit, self.key, self.public, min_launcher_version='3.1.0')
        self.assertEqual(meta['version'], '3.1.1')
        rel_dir = self.cache / 'releases' / meta['release_id']
        verified = verify_release(rel_dir / 'wis-payload.zip', rel_dir / 'payload_meta.json', self.public)
        self.assertEqual(verified['release_id'], meta['release_id'])

        for bad_vm in (
            {'source_commit': self.commit, 'status': 'not_run', 'restart_verified': False, 'anti_leak_verified': False},
            {'source_commit': self.commit, 'status': 'WAIVED_BY_OPERATOR', 'operator_confirmed': False, 'restart_verified': False, 'anti_leak_verified': False, 'reason': 'Ručni test'},
            {'source_commit': self.commit, 'status': 'WAIVED_BY_OPERATOR', 'operator_confirmed': True, 'restart_verified': False, 'anti_leak_verified': False, 'reason': '   '},
            {'source_commit': self.commit, 'status': 'WAIVED_BY_OPERATOR', 'operator_confirmed': True, 'restart_verified': True, 'anti_leak_verified': False, 'reason': 'Kontradikcija'},
        ):
            (bundle311 / 'vm-validation.json').write_text(json.dumps(bad_vm, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ReleaseError):
                publish_release(bundle311, self.cache, '3.1.1', self.commit, self.key, self.public, min_launcher_version='3.1.0')

    def test_v3_staging_channel_isolation_and_three_component_versions(self):
        bundle_st = self._make_v310_bundle('bundle_staging', '3.6.0')
        ver_doc = {
            'name': 'wis',
            'version': '3.6.0',
            'components': {
                'iso': {'version': '3.6.0'},
                'launcher': {'version': '3.6.0'},
                'ui': {'version': '3.6.0'},
            },
            'compatibility': {
                'min_launcher_version': '3.1.0',
                'min_servicehub_api': '1.0',
            },
        }
        (bundle_st / 'version.json').write_text(json.dumps(ver_doc), encoding='utf-8')
        att = json.loads((bundle_st / 'build-attestation.json').read_text(encoding='utf-8'))
        att['component_versions'] = {'iso': '3.6.0', 'launcher': '3.6.0', 'ui': '3.6.0'}
        (bundle_st / 'build-attestation.json').write_text(json.dumps(att), encoding='utf-8')

        st_cache = self.workspace / 'staging_cache'
        meta = publish_release(
            bundle_st, st_cache, '3.6.0', self.commit, self.staging_key, self.staging_public,
            min_launcher_version='3.1.0', channel='staging',
        )
        self.assertEqual(meta['schema_version'], 3)
        self.assertEqual(meta['channel'], 'staging')
        self.assertTrue(meta['signed_payload'].startswith('WIS|v3|staging|3.6.0|'))
        self.assertEqual(meta['signed_payload'], canonical(meta))

        rel_dir = st_cache / 'releases' / meta['release_id']
        # Staging prolazi sa staging ključem i očekivanim staging kanalom
        verified = verify_release(
            rel_dir / 'wis-payload.zip', rel_dir / 'payload_meta.json',
            self.staging_public, expected_channel='staging',
        )
        self.assertEqual(verified['channel'], 'staging')

        # Staging manifest MORA pasti sa prod ključem ili na prod kanalu
        with self.assertRaises(ReleaseError):
            verify_release(rel_dir / 'wis-payload.zip', rel_dir / 'payload_meta.json', self.public, expected_channel='staging')
        with self.assertRaises(ReleaseError):
            verify_release(rel_dir / 'wis-payload.zip', rel_dir / 'payload_meta.json', self.staging_public, expected_channel='production')

        # Legacy prod manifest (v2) MORA pasti na staging kanalu i sa staging ključem
        with self.assertRaises(ReleaseError):
            verify_release(self.release_dir / 'wis-payload.zip', self.release_dir / 'payload_meta.json', self.public, expected_channel='staging')
        with self.assertRaises(ReleaseError):
            verify_release(self.release_dir / 'wis-payload.zip', self.release_dir / 'payload_meta.json', self.staging_public, expected_channel='production')

        # Staging sa pogrešnim (prod) ključem pri objavi mora biti odbijen
        with self.assertRaises(ReleaseError):
            publish_release(
                bundle_st, st_cache, '3.6.0', self.commit, self.key, self.staging_public,
                min_launcher_version='3.1.0', channel='staging',
            )

    def test_prepare_media_staging_channel_and_build_iso_markers(self):
        # Pripremi staging javni ključ u test workspace-u
        shutil.copy2(self.staging_public, self.workspace / 'Launcher/trusted_public_key.staging.xml')
        bundle_st = self._make_v310_bundle('bundle_media_staging', '3.6.0')
        st_cache = self.workspace / 'media_staging_cache'
        st_meta = publish_release(
            bundle_st, st_cache, '3.6.0', self.commit, self.staging_key, self.staging_public,
            min_launcher_version='3.1.0', channel='staging',
        )
        st_release_dir = st_cache / 'releases' / st_meta['release_id']

        # Prod manifest (v2) mora biti odbijen na staging prepare_media
        with self.assertRaises(ReleaseError):
            self.media.prepare_media(self.root, self.release_dir, channel='staging')

        # Validan staging manifest (v3) prolazi i upisuje channel="staging" u atestaciju
        att = self.media.prepare_media(self.root, st_release_dir, channel='staging')
        self.assertEqual(att.get('channel'), 'staging')
        self.assertEqual(self.media.verify_media(self.root, channel='staging')['channel'], 'staging')

        # Unakrsna verify_media provera mora pasti
        with self.assertRaises(ReleaseError):
            self.media.verify_media(self.root, channel='production')

        # Build-Iso.py staging tag, naziv i Volume ID
        build_iso = load_script('Build-Iso')
        prof = build_iso.detect_wim_image_profile(
            self.root, selected_image='install.esd', iso_profile='lean',
            image_type_override='golden', wim_version_override='26200.8037-golden',
            channel='staging',
        )
        self.assertEqual(prof['channel'], 'staging')
        self.assertEqual(prof['image_type'], 'golden-staging')
        tag = build_iso.format_image_profile_tag(prof)
        self.assertIn('IMAGE_TYPE=golden-staging\r\n', tag)
        self.assertIn('CHANNEL=staging\r\n', tag)
        self.assertIn('PROFILE_SIGNATURE=golden-staging|26200.8037-golden\r\n', tag)

        out_path = build_iso.get_default_output_path(self.root, profile='full', channel='staging')
        self.assertTrue(out_path.name.endswith('-Staging.iso'), out_path.name)
        builder = build_iso.IsoBuilder(
            project_root=self.root, output_path=self.workspace / 'out',
            profile='lean', channel='staging', dry_run=True, skip_media_verify=True,
        )
        self.assertTrue(builder.output_path.name.endswith('-Staging.iso'), builder.output_path.name)
        build_iso_src = (ROOT / 'ISO' / 'Skripte' / 'Build-Iso.py').read_text(encoding='utf-8')
        self.assertIn('volume_id = "WIS_STAGING" if self.channel == "staging" else "WIS_WIN11"', build_iso_src)

    def test_firstlogon_setupcomplete_and_winpe_staging_isolation(self):
        first_logon = (ROOT / 'ISO' / 'FirstLogon.ps1').read_text(encoding='utf-8')
        self.assertIn("$localChannel = 'production'", first_logon)
        self.assertIn("[IMP-125c] Detektovan Channel=staging — preskacem prod NAS ClientToken sync.", first_logon)
        self.assertIn("elseif (-not $localHasToken)", first_logon)

        setup_complete = (ROOT / 'ISO' / 'SetupComplete.ps1').read_text(encoding='utf-8')
        self.assertIn("Channel     = 'production'", setup_complete)
        self.assertIn("http://192.168.170.254:8081", setup_complete)
        self.assertIn("$req.Headers.Add('X-Environment', $hubCfg.Channel)", setup_complete)
        self.assertIn("$req.Headers.Add('X-Client-System', 'wis')", setup_complete)

        acc_pe = (ROOT / 'ISO' / 'WIS-AcceleratePE.cmd').read_text(encoding='utf-8')
        self.assertIn('set "NAS_WIN11_DIR=win11-staging"', acc_pe)
        self.assertIn('call "X:\\Windows\\System32\\WIS-ConnectNAS.cmd" Y: !NAS_WIN11_DIR!', acc_pe)
        self.assertIn('Z:\\win11-staging nije pronadjen', acc_pe)

        conn_nas = (ROOT / 'ISO' / 'WIS-ConnectNAS.cmd').read_text(encoding='utf-8')
        self.assertIn('set "NAS_WIN11_SUB=%~2"', conn_nas)
        self.assertIn('find.exe /I "CHANNEL=staging" "Y:\\WIS_IMAGE_PROFILE.tag"', conn_nas)
        self.assertIn('\\\\truenas.servis\\!NAS_SHARE!\\!NAS_WIN11_SUB!', conn_nas)
