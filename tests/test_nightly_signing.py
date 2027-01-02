"""Synthetic archives and mocked signing tools ONLY. No credentials or native signing."""
import contextlib
import copy
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import nightly_signing as s
import test_nightly_policy as fixture


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        ownership = patch.dict(os.environ, {"GITHUB_WORKSPACE": str(ROOT.resolve()), "RUNNER_TEMP": str(self.root)})
        ownership.start(); self.addCleanup(ownership.stop)
        case = fixture.PolicyTests('test_green_gate_is_read_only_and_exact_source'); case.setUp()
        self.case = case
        self.env = {**case.env, 'RUNNER_TEMP': str(self.root),
                    'NIGHTLY_WINDOWS_PUBLISHER_SUBJECT': 'CN=Fixture Publisher',
                    'WINDOWS_CERTIFICATE': 'synthetic-not-a-certificate',
                    'WINDOWS_CERTIFICATE_PASSWORD': 'synthetic-not-a-password'}
        self.asset = 'photocraft-'+case.prepared['version']+'-windows-x86_64-nightly.zip'
        self.archive = self.root/(self.asset[:-4]+'.unsigned.zip')
        self.pe = bytearray(256); self.pe[:2] = b'MZ'; self.pe[60:64] = (64).to_bytes(4,'little')
        self.pe[64:70] = b'PE\0\0\x64\x86'; self.pe[156:158] = b'\x02\x00'
        with zipfile.ZipFile(self.archive,'w') as z:
            z.writestr('photocraft.exe',self.pe); z.writestr('LICENSE','synthetic notice')
        self.unsigned = s.sha(self.archive)
        self.identity = self.root/'identity'; self.identity.mkdir()
        (self.identity/'nightly-identity.json').write_text(json.dumps(case.prepared))
        (self.identity/'nightly-producer-policy.json').write_text(json.dumps(case.policy))
        self.ih = s.a.fingerprint(self.identity,'identity')
        self.receipt_dir = self.root/'receipt'; self.receipt_dir.mkdir()
        self.final = 'f'*64

    def test_signing_paths_reject_foreign_and_symlinked_locations_before_io(self):
        with tempfile.TemporaryDirectory() as outside:
            link=self.root/'linked';link.symlink_to(self.root,target_is_directory=True)
            for output in (Path(outside)/'payload',link/'payload',self.root/'child/../payload'):
                with self.subTest(output=output),patch.object(s.n,'regular_file',side_effect=AssertionError('archive must not open')):
                    with self.assertRaises(ValueError):s.windows_unpack(self.archive,output)
                with self.assertRaises(ValueError):self.verify(self.unsigned,directory=output)
            self.assertFalse((Path(outside)/'payload').exists())
            self.assertFalse((self.root/'payload').exists())

    def receipt(self):
        data = s.receipt_data('windows-x86_64',self.asset,self.ih,self.unsigned,self.final,
                              self.env['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT'],self.env)
        (self.receipt_dir/s.RECEIPT).write_text(json.dumps(data))
        return data, s.sha(self.receipt_dir/s.RECEIPT)

    def verify(self,digest,**kw):
        values = dict(directory=self.receipt_dir,expected_sha256=digest,platform='windows-x86_64',asset=self.asset,
                      identity_sha256=self.ih,unsigned_sha256=self.unsigned,final_sha256=self.final,environment=self.env)
        values.update(kw); return s.verify_receipt(**values)

    def test_hardened_runtime_flags_are_exact_and_linear_on_long_input(self):
        for value in ('CodeDirectory v=20500 flags=0x10000(runtime) hashes=x',
                      'CodeDirectory v=20500 flags=0x10002(adhoc,runtime) hashes=x'):
            with self.subTest(value=value):
                self.assertTrue(s.hardened_runtime(value))
        for value in ('CodeDirectory flags=0x10000(noruntime)',
                      'CodeDirectory flags=0x0(runtime)',
                      'CodeDirectory flags=0x10000(runtime',
                      'CodeDirectory flags=0xnothex(runtime)',
                      'Other flags=0x10000(runtime)',
                      'CodeDirectory ' + 'flags=0x1(' * 15000):
            with self.subTest(value=value[:80]):
                self.assertFalse(s.hardened_runtime(value))

    def test_signing_command_rejects_unreviewed_tools_and_control_characters(self):
        for argv in ([], ['/tmp/downloaded-payload'], ['pwsh', 'bad\nargument'],
                     ['/usr/bin/gpg', 'bad\0argument'], ['/bin/bash', 'bad\rargument']):
            with self.subTest(argv=argv), patch.object(s.subprocess, 'run', side_effect=AssertionError('process forbidden')):
                with self.assertRaises(ValueError):
                    s.command(argv)

    def test_signing_command_preserves_argv_without_shell_interpretation(self):
        argv = ['pwsh', '-File', 'trusted script.ps1', '-Root', 'directory with spaces']
        completed = s.subprocess.CompletedProcess(argv, 0, b'fixture\n', b'')
        with patch.object(s.subprocess, 'run', return_value=completed) as process:
            self.assertEqual(s.command(argv), 'fixture')
        self.assertEqual(process.call_args.args[0], argv)
        self.assertFalse(process.call_args.kwargs.get('shell', False))

    def test_signing_command_path_operands_cannot_be_interpreted_as_options(self):
        signature, payload = Path('-signature.asc'), Path('-payload')
        completed = s.subprocess.CompletedProcess([], 0, b'', b'')
        with patch.object(s.subprocess, 'run', return_value=completed) as process:
            s.command(['/usr/bin/gpgv', signature, payload])
        self.assertEqual(process.call_args.args[0], ['/usr/bin/gpgv', str(signature.absolute()), str(payload.absolute())])

    def test_windows_pfx_or_complete_azure_required(self):
        self.assertTrue(s.require_config('windows-x86_64',self.env))
        for missing in s.WINDOWS_SECRETS:
            bad = dict(self.env); del bad[missing]
            with self.subTest(missing=missing), self.assertRaises(ValueError): s.require_config('windows-x86_64',bad)
        azure = {**self.env, **{name:'fixture' for name in s.AZURE_SECRETS}}
        del azure['WINDOWS_CERTIFICATE']; del azure['WINDOWS_CERTIFICATE_PASSWORD']
        self.assertTrue(s.require_config('windows-x86_64',azure))
        for missing in s.AZURE_SECRETS:
            bad = dict(azure); del bad[missing]
            with self.subTest(missing=missing), self.assertRaises(ValueError): s.require_config('windows-x86_64',bad)

    def test_partial_pfx_does_not_silently_fall_back_to_azure(self):
        bad = {**self.env, **{name:'fixture' for name in s.AZURE_SECRETS}}
        del bad['WINDOWS_CERTIFICATE_PASSWORD']
        with self.assertRaises(ValueError): s.require_config('windows-x86_64',bad)

    def test_missing_reviewed_windows_publisher_is_not_valid_configuration(self):
        for value in ('', 'CN=fixture\nother', 'x'*1025):
            with self.subTest(value=value), self.assertRaises(ValueError):
                s.require_config('windows-x86_64',{**self.env,'NIGHTLY_WINDOWS_PUBLISHER_SUBJECT':value})

    def test_mac_requires_all_secrets_and_exact_reviewed_team(self):
        env = {**self.env, **{name:'fixture' for name in s.APPLE_SECRETS},
               'APPLE_TEAM_ID':'ABCDEFGHIJ','NIGHTLY_APPLE_TEAM_ID':'ABCDEFGHIJ'}
        self.assertTrue(s.require_config('macos-aarch64',env))
        for key in s.APPLE_SECRETS+('NIGHTLY_APPLE_TEAM_ID',):
            bad = dict(env); del bad[key]
            with self.subTest(key=key),self.assertRaises(ValueError): s.require_config('macos-aarch64',bad)
        with self.assertRaises(ValueError): s.require_config('macos-aarch64',{**env,'APPLE_TEAM_ID':'OTHERTEAM1'})

    def test_linux_requires_existing_secret_name(self):
        with self.assertRaises(ValueError): s.require_config('linux-x86_64',{})
        self.assertTrue(s.require_config('linux-x86_64',{'LINUX_SIGNING_KEY':'fixture','NIGHTLY_LINUX_SIGNING_FINGERPRINT':'A'*40}))

    def test_mac_producer_and_signer_require_their_own_checkout_inputs(self):
        packaging = self.root / 'packaging/macos'
        packaging.mkdir(parents=True)
        script = packaging / 'nightly.sh'
        script.write_text('#!/bin/sh\n')
        with patch.object(s, 'command', side_effect=AssertionError('process forbidden')):
            self.assertTrue(s.producer_adapter('macos-aarch64', self.root))
            with self.assertRaisesRegex(ValueError, 'nightly-sign.sh'):
                s.adapter('macos-aarch64', self.root)
            (packaging / 'entitlements.plist').write_text('fixture')
            with self.assertRaisesRegex(ValueError, 'nightly-sign.sh'):
                s.adapter('macos-aarch64', self.root)
            (packaging / 'nightly-sign.sh').write_text('#!/bin/sh\n')
            (packaging / 'import-cert.sh').write_text('#!/bin/sh\n')
            self.assertTrue(s.adapter('macos-aarch64', self.root))
            script.unlink()
            with self.assertRaisesRegex(ValueError, 'nightly.sh'):
                s.producer_adapter('macos-aarch64', self.root)

    def test_missing_mac_actual_adapter_refuses_without_any_process(self):
        with patch.object(s,'command',side_effect=AssertionError('process forbidden')),self.assertRaisesRegex(ValueError,'missing actual'):
            s.adapter('macos-aarch64',self.root)

    def test_missing_linux_reviewed_key_refuses(self):
        with self.assertRaisesRegex(ValueError,'nightly-linux-signing-key.asc'): s.adapter('linux-x86_64',self.root)

    def test_untrusted_trigger_repository_branch_and_identity_refuse(self):
        for key,value in (('GITHUB_EVENT_NAME','pull_request_target'),('GITHUB_REPOSITORY','fork/photocraft'),
                          ('GITHUB_REF','refs/heads/other'),('TOOLING_REVISION','0'*40),('GITHUB_RUN_ATTEMPT','0')):
            with self.subTest(key=key),self.assertRaises(ValueError): s.context({**self.env,key:value})

    def test_receipt_binds_original_unsigned_and_final_signed_bytes_separately(self):
        data,digest = self.receipt()
        self.assertEqual(self.verify(digest),data)
        self.assertNotEqual(data['unsigned_sha256'],data['final_sha256'])
        for key,value in (('unsigned_sha256','a'*64),('final_sha256',self.unsigned),('identity_sha256','b'*64),
                          ('asset','other-nightly.zip')):
            with self.subTest(key=key),self.assertRaises(ValueError): self.verify(digest,**{key:value})

    def test_receipt_replacement_refuses_independent_signer_hash(self):
        _,digest = self.receipt()
        (self.receipt_dir/s.RECEIPT).write_text('{}')
        with self.assertRaisesRegex(ValueError,'independent signer'): self.verify(digest)

    def test_self_consistent_receipt_cannot_replace_source_run_tooling_or_signer(self):
        for key,value in (('source_commit','c'*40),('run_id','3333'),('run_attempt','2'),('tooling_revision','d'*40),
                          ('signer','CN=Other Publisher'),('verified',False),('method','unsigned')):
            data,_ = self.receipt(); data[key]=value
            (self.receipt_dir/s.RECEIPT).write_text(json.dumps(data))
            with self.subTest(key=key),self.assertRaises(ValueError): self.verify(s.sha(self.receipt_dir/s.RECEIPT))

    def test_receipt_extra_file_or_field_refuses(self):
        data,digest = self.receipt(); (self.receipt_dir/'extra').write_text('x')
        with self.assertRaises(ValueError): self.verify(digest)
        (self.receipt_dir/'extra').unlink(); data['extra']=True
        (self.receipt_dir/s.RECEIPT).write_text(json.dumps(data))
        with self.assertRaises(ValueError): self.verify(s.sha(self.receipt_dir/s.RECEIPT))

    def test_bounded_windows_unpack_preserves_exact_gui_only_inventory(self):
        output = s.windows_unpack(self.archive,self.root/'payload')
        self.assertEqual((output/'photocraft.exe').read_bytes(),bytes(self.pe))
        self.assertEqual({p.name for p in output.iterdir()},{'photocraft.exe','LICENSE'})

    def test_windows_archive_scripts_traversal_cli_portable_dll_duplicates_refuse(self):
        for index,name in enumerate(('../evil','payload.ps1','photocraft-cli.exe','portable.txt','payload.dll','PHOTOCRAFT.EXE')):
            archive = self.root/f'bad{index}.zip'
            with zipfile.ZipFile(archive,'w') as z:
                z.writestr('photocraft.exe',self.pe); z.writestr(name,'fixture')
            with self.subTest(name=name),self.assertRaises(ValueError): s.windows_unpack(archive,self.root/f'bad-out{index}')

    def test_optional_cli_must_be_a_console_executable(self):
        cli = self.pe.copy()
        cli[156:158] = (3).to_bytes(2, 'little')
        for index, data in enumerate((cli, self.pe)):
            with zipfile.ZipFile(self.archive, 'w') as archive:
                archive.writestr('photocraft.exe', self.pe)
                archive.writestr('photocraft-cli.exe', data)
            output = self.root / f'unpacked-{index}'
            if data == cli:
                s.windows_unpack(self.archive, output)
                self.assertEqual((output / 'photocraft-cli.exe').read_bytes(), cli)
            else:
                with self.assertRaisesRegex(ValueError, 'subsystem'):
                    s.windows_unpack(self.archive, output)

    def test_windows_link_and_invalid_pe_refuse(self):
        archive = self.root/'link.zip'; member=zipfile.ZipInfo('photocraft.exe'); member.create_system=3
        member.external_attr=(stat.S_IFLNK|0o777)<<16
        with zipfile.ZipFile(archive,'w') as z: z.writestr(member,'other')
        with self.assertRaises(ValueError): s.windows_unpack(archive,self.root/'link-out')
        with zipfile.ZipFile(archive,'w') as z: z.writestr('photocraft.exe','not PE')
        with self.assertRaisesRegex(ValueError,'not a PE'): s.windows_unpack(archive,self.root/'not-pe')

    def test_windows_zip_central_bound_checked_before_zipfile(self):
        self.archive.write_bytes(b'not a ZIP')
        with patch.object(s.zipfile,'ZipFile',side_effect=AssertionError('allocation forbidden')),self.assertRaises(ValueError):
            s.windows_unpack(self.archive,self.root/'payload')

    def test_mock_signing_repack_then_verifies_final_archive_without_payload_execution(self):
        calls=[]
        def process(argv,**kwargs):
            calls.append([str(x) for x in argv])
            self.assertEqual(argv[0],'pwsh')
            self.assertIn('nightly_signing_windows.ps1',str(argv[3]))
            if argv[argv.index('-Mode')+1]=='sign':
                # The shared script signs, under the app's own name and repository; nothing of the
                # app checkout (self.root here, which has no sign.ps1) runs beside the keys.
                signer=Path(argv[argv.index('-Signer')+1])
                self.assertEqual(signer,ROOT/'actions/setup-windows-signing/sign.ps1')
                self.assertTrue(signer.is_file())
                self.assertEqual(kwargs['env']['CRAFT_SIGN_PRODUCT'],'PhotoCraft')
                self.assertEqual(kwargs['env']['CRAFT_SIGN_URL'],'https://github.com/storytold/photocraft')
                path=Path(argv[argv.index('-Root')+1])/'photocraft.exe'
                path.write_bytes(path.read_bytes()+b'SYNTHETIC-SIGNATURE-NOT-A-SIGNATURE')
                return ''
            return self.env['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT']
        output=self.root/self.asset
        with patch.object(s,'command',side_effect=process):
            signer=s.sign_windows(self.root,self.archive,output,self.env,self.case.prepared['version'])
        self.assertEqual(signer,self.env['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT'])
        self.assertNotEqual(s.sha(output),self.unsigned)
        self.assertEqual(s.sha(self.archive),self.unsigned)
        self.assertEqual(len(calls),3) # app sign plus payload and final-ZIP verification
        self.assertTrue(all('photocraft.exe' != Path(argv[0]).name for argv in calls))

    def test_signing_process_failure_produces_no_final_package(self):
        with patch.object(s,'command',side_effect=s.subprocess.CalledProcessError(1,['mock'])),self.assertRaises(s.subprocess.CalledProcessError):
            s.sign_windows(self.root,self.archive,self.root/self.asset,self.env,self.case.prepared['version'])
        self.assertFalse((self.root/self.asset).exists())

    def test_real_sign_cli_refuses_missing_config_before_any_tool_or_payload(self):
        with patch.object(sys,'argv',['fixture','sign','--platform','windows-x86_64']),\
             patch.dict(os.environ,self.case.env,clear=True),\
             patch.object(s,'command',side_effect=AssertionError('process forbidden')),self.assertRaises(SystemExit) as error:
            s.main()
        self.assertEqual(error.exception.code,1)

    def test_real_sign_cli_uses_final_hash_and_exact_unsigned_handoff_name(self):
        source=self.root/'source'; source.mkdir()
        (source/'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.0.0"\n')
        final=self.root/'signed'/self.asset; receipts=self.root/'cli-receipt'; output=self.root/'github-output'
        args=['fixture','sign','--platform','windows-x86_64','--source',str(source),
              '--registry',str(ROOT/'nightly-apps.json'),'--version',self.case.prepared['version'],
              '--identity-directory',str(self.identity),'--identity-sha256',self.ih,
              '--archive',str(self.archive),'--unsigned-sha256',self.unsigned,'--asset',self.asset,
              '--output',str(final),'--receipt-directory',str(receipts)]
        def fake(source,archive,output,env,version):
            output.write_bytes(b'new synthetic signed package, not native proof')
            return env['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT']
        with patch.object(sys,'argv',args),patch.dict(os.environ,{**self.env,'GITHUB_OUTPUT':str(output)},clear=True),\
             patch.object(s,'sign_windows',side_effect=fake),contextlib.redirect_stdout(io.StringIO()): s.main()
        data=json.loads((receipts/s.RECEIPT).read_text())
        self.assertEqual(data['final_sha256'],s.sha(final))
        self.assertEqual(data['unsigned_sha256'],self.unsigned)
        self.assertIn('sha256='+s.sha(final),output.read_text())
        self.assertEqual(s.sha(self.archive),self.unsigned)

    def test_real_sign_cli_refuses_foreign_or_linked_receipt_directory_before_signing(self):
        source=self.root/'source'; source.mkdir()
        (source/'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.0.0"\n')
        with tempfile.TemporaryDirectory() as outside:
            link=self.root/'receipt-link'; link.symlink_to(Path(outside),target_is_directory=True)
            for index,receipts in enumerate((Path(outside)/'receipt',link/'receipt',self.root/'x/../receipt')):
                final=self.root/('signed-'+str(index))/self.asset
                args=['fixture','sign','--platform','windows-x86_64','--source',str(source),
                      '--registry',str(ROOT/'nightly-apps.json'),'--version',self.case.prepared['version'],
                      '--identity-directory',str(self.identity),'--identity-sha256',self.ih,
                      '--archive',str(self.archive),'--unsigned-sha256',self.unsigned,'--asset',self.asset,
                      '--output',str(final),'--receipt-directory',str(receipts)]
                with self.subTest(receipts=receipts),patch.object(sys,'argv',args),patch.dict(os.environ,self.env,clear=True),\
                     patch.object(s,'sign_windows',side_effect=AssertionError('signing must not start')),\
                     contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit) as error: s.main()
                self.assertEqual(error.exception.code,1); self.assertFalse(final.parent.exists())
            self.assertEqual(list(Path(outside).iterdir()),[]); self.assertEqual(list(self.receipt_dir.iterdir()),[])

    def test_mac_signer_timeout_propagates_from_the_app_owned_adapter(self):
        packaging = self.root / 'packaging/macos'
        packaging.mkdir(parents=True)
        for name in ('nightly.sh', 'nightly-sign.sh', 'import-cert.sh'):
            (packaging / name).write_text('#!/bin/sh\n')
        with patch.object(s, 'command', side_effect=s.subprocess.TimeoutExpired('/bin/bash', 1)) as command:
            with self.assertRaises(s.subprocess.TimeoutExpired):
                s.sign_mac('macos-aarch64', self.root, self.archive, self.root/'final', self.env)
        self.assertEqual(command.call_args.args[0][:2], ['/bin/bash', packaging/'nightly-sign.sh'])
        self.assertEqual(command.call_args.kwargs['timeout'], s.MAC_SIGN_TIMEOUT)

    def test_apple_lookup_retries_failed_lookups_and_gives_up_after_the_limit(self):
        failures=[s.subprocess.CalledProcessError(68,['stapler']),s.subprocess.TimeoutExpired(['spctl'],120)]
        timeouts=[]
        def flaky(timeout):
            timeouts.append(timeout)
            if failures: raise failures.pop(0)
            return 'ok'
        with patch.object(s.time,'sleep') as sleep:
            self.assertEqual(s.apple_lookup(flaky),'ok')
        self.assertEqual([c.args[0] for c in sleep.call_args_list],[s.LOOKUP_WAIT,2*s.LOOKUP_WAIT])
        self.assertTrue(all(0 < value <= s.LOOKUP_TIMEOUT for value in timeouts))
        calls=[]
        def down(timeout):
            calls.append(timeout); raise s.subprocess.CalledProcessError(68,['stapler'])
        with patch.object(s.time,'sleep'),self.assertRaises(s.subprocess.CalledProcessError):
            s.apple_lookup(down)
        self.assertEqual(len(calls),s.LOOKUP_ATTEMPTS)

    def test_apple_lookup_enforces_shared_deadline_and_bounded_attempt_timeouts(self):
        now=[0.0]
        def advance(seconds): now[0]+=seconds
        def clock(): return now[0]
        deadline=clock()+s.LOOKUP_BUDGET
        # First lookup burns 5 quick failures (450 s of waits) before succeeding on attempt 6.
        stapler_left=s.LOOKUP_ATTEMPTS-1
        def stapler(timeout):
            nonlocal stapler_left
            self.assertLessEqual(timeout,s.LOOKUP_TIMEOUT)
            self.assertLessEqual(timeout,deadline-clock())
            if stapler_left:
                stapler_left-=1; raise s.subprocess.CalledProcessError(68,['stapler'])
            return 'stapled'
        # Second lookup times out on every attempt and must stop within the remaining shared budget.
        spctl_timeouts=[]
        def spctl(timeout):
            spctl_timeouts.append(timeout)
            self.assertLessEqual(timeout,s.LOOKUP_TIMEOUT)
            self.assertLessEqual(timeout,deadline-clock())
            advance(timeout)
            raise s.subprocess.TimeoutExpired(['spctl'],timeout)
        with patch.object(s.time,'monotonic',side_effect=clock),patch.object(s.time,'sleep',side_effect=advance):
            self.assertEqual(s.apple_lookup(stapler,deadline=deadline),'stapled')
            with self.assertRaises(s.subprocess.TimeoutExpired):
                s.apple_lookup(spctl,deadline=deadline)
            # Exhausted deadline fails closed without invoking the lookup or sleeping.
            with self.assertRaises(s.subprocess.TimeoutExpired):
                s.apple_lookup(lambda timeout:self.fail('must not run past deadline'),deadline=deadline)
        self.assertGreater(len(spctl_timeouts),0)
        self.assertLess(len(spctl_timeouts),s.LOOKUP_ATTEMPTS)
        self.assertLessEqual(clock(),deadline)
        # Both macOS verify jobs leave setup/teardown headroom beyond the shared lookup budget.
        release=(ROOT/'.github/workflows/nightly-release.yml').read_text()
        for job in ('verify-macos','verify-macos-intel'):
            block=re.split(r'\n  [A-Za-z0-9_-]+:\n',release.split('  '+job+':\n',1)[1],maxsplit=1)[0]
            limit=int(re.search(r'(?m)^    timeout-minutes: ([0-9]+)$',block)[1])*60
            self.assertLessEqual(s.LOOKUP_BUDGET+300,limit)

    def test_mac_verify_does_not_retry_gatekeeper_denial_and_shares_lookup_budget(self):
        archive=self.root/'mac-denial.zip'; archive.write_bytes(b'synthetic zip')
        details=('Identifier=ai.storyteller.photocraft.nightly\nAuthority=Developer ID Application: Fixture\nTeamIdentifier=ABCDEFGHIJ\n'
                 'Timestamp=Fixture\nCodeDirectory v=20500 flags=0x10000(runtime) hashes=fixture\n')
        gatekeeper='/x/PhotoCraft Nightly.app: accepted\nsource=Notarized Developer ID\norigin=Developer ID Application: Fixture (ABCDEFGHIJ)\n'
        rejected='/x/PhotoCraft Nightly.app: rejected\nsource=Unnotarized Developer ID\n'
        env={**self.env,'NIGHTLY_APPLE_TEAM_ID':'ABCDEFGHIJ'}
        stapler_timeouts=[]
        def tool(argv,**kw):
            if 'stapler' in argv: stapler_timeouts.append(kw.get('timeout'))
            return 'arm64' if str(argv[0])=='/usr/bin/lipo' else ''
        def make_deny(body,calls):
            def run(argv,**kw):
                if argv[0]=='/usr/sbin/spctl':
                    calls.append(kw.get('timeout'))
                    return s.subprocess.CompletedProcess(argv,3,body.encode(),b'')
                return s.subprocess.CompletedProcess(argv,0,details.encode(),b'')
            return run
        # Exit 3 is Gatekeeper's completed assessment denial: fail closed immediately with no retries,
        # even if stdout were somehow crafted to look accepted.
        for index,body in enumerate((rejected,gatekeeper)):
            spctl_calls=[]
            with self.subTest(denial=index),patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=tool),\
                 patch.object(s.subprocess,'run',side_effect=make_deny(body,spctl_calls)),patch.object(s.time,'sleep') as sleep,\
                 self.assertRaisesRegex(ValueError,'Gatekeeper'):
                s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/f'mac-deny{index}')
            self.assertEqual(len(spctl_calls),1)
            sleep.assert_not_called()
        self.assertTrue(stapler_timeouts and all(t is not None and 0 < t <= s.LOOKUP_TIMEOUT for t in stapler_timeouts))
        # A non-denial spctl error (e.g. exit 1 subsystem/lookup failure) IS retried and recovers.
        spctl_results=[s.subprocess.CompletedProcess(['/usr/sbin/spctl'],1,b'errSecInternalComponent',b''),
                       s.subprocess.CompletedProcess(['/usr/sbin/spctl'],0,gatekeeper.encode(),b'')]
        def flaky_spctl(argv,**kw):
            if argv[0]=='/usr/sbin/spctl': return spctl_results.pop(0)
            return s.subprocess.CompletedProcess(argv,0,details.encode(),b'')
        with patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=tool),\
             patch.object(s.subprocess,'run',side_effect=flaky_spctl),patch.object(s.time,'sleep') as sleep:
            self.assertEqual(s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/'mac-recover'),'ABCDEFGHIJ')
        self.assertEqual(len(sleep.call_args_list),1)
        # Stapler retries and spctl timeouts inside mac_verify share one deadline within LOOKUP_BUDGET.
        now=[0.0]
        def advance(seconds): now[0]+=seconds
        stapler_left=[s.LOOKUP_ATTEMPTS-1]
        def slow_tool(argv,**kw):
            if 'stapler' in argv:
                self.assertLessEqual(kw['timeout'],s.LOOKUP_TIMEOUT)
                if stapler_left[0]:
                    stapler_left[0]-=1; raise s.subprocess.CalledProcessError(68,argv)
            return 'arm64' if str(argv[0])=='/usr/bin/lipo' else ''
        def hanging_spctl(argv,**kw):
            if argv[0]=='/usr/sbin/spctl':
                advance(kw['timeout'])
                raise s.subprocess.TimeoutExpired(argv,kw['timeout'])
            return s.subprocess.CompletedProcess(argv,0,details.encode(),b'')
        with patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=slow_tool),\
             patch.object(s.subprocess,'run',side_effect=hanging_spctl),\
             patch.object(s.time,'monotonic',side_effect=lambda:now[0]),patch.object(s.time,'sleep',side_effect=advance),\
             self.assertRaises(s.subprocess.TimeoutExpired):
            s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/'mac-budget')
        self.assertLessEqual(now[0],s.LOOKUP_BUDGET)

    def test_mac_verify_accepts_owned_output_with_links_inside_the_extracted_bundle(self):
        # The boundary confines the verification directory, not bundle contents: framework
        # links are produced by ditto and judged only by codesign/stapler/spctl (mocked here).
        output=self.root/'mac verify'/'payload'; output.parent.mkdir()
        details=('Identifier=ai.storyteller.photocraft.nightly\nAuthority=Developer ID Application: Fixture (ABCDE12345)\nTeamIdentifier=ABCDE12345\n'
                 'Timestamp=Nov 22, 2026\nCodeDirectory v=20500 flags=0x10000(runtime) hashes=x\n')
        gatekeeper='/x: accepted\nsource=Notarized Developer ID\norigin=Developer ID Application: Fixture (ABCDE12345)\n'
        calls=[]
        def tool(argv,**kwargs):
            calls.append([str(arg) for arg in argv])
            if argv[0]=='/usr/bin/ditto':
                app=Path(argv[-1])/'PhotoCraft Nightly.app'; (app/'Contents/MacOS').mkdir(parents=True)
                (app/'Contents/MacOS/PhotoCraft').write_bytes(b'synthetic')
                (app/'Contents/MacOS/photocraft-cli').write_bytes(b'synthetic cli')
                versions=app/'Contents/Frameworks/Fixture.framework/Versions'; (versions/'A').mkdir(parents=True)
                (versions/'Current').symlink_to('A',target_is_directory=True)
            return 'arm64' if argv[0]=='/usr/bin/lipo' else ''
        def system(argv,**kwargs):
            calls.append([str(arg) for arg in argv])
            return s.subprocess.CompletedProcess(argv,0,(gatekeeper if argv[0]=='/usr/sbin/spctl' else details).encode(),b'')
        with patch.object(s.u,'verify_archive',return_value={}),patch.object(s,'command',side_effect=tool),\
             patch.object(s.subprocess,'run',side_effect=system):
            self.assertEqual(s.mac_verify(self.archive,'v',{},{'NIGHTLY_APPLE_TEAM_ID':'ABCDE12345'},output),'ABCDE12345')
        self.assertTrue((output/'PhotoCraft Nightly.app/Contents/Frameworks/Fixture.framework/Versions/Current').is_symlink())
        # Every GUI check main required still runs, with the two nested CLI codesign calls between them.
        self.assertEqual([Path(call[0]).name for call in calls],['ditto','lipo','codesign','codesign','codesign','codesign','xcrun','spctl'])
        app = str(output/'PhotoCraft Nightly.app')
        cli = str(output/'PhotoCraft Nightly.app/Contents/MacOS/photocraft-cli')
        self.assertEqual(calls[2:6],[['/usr/bin/codesign', '--verify', '--strict', '--deep', app],['/usr/bin/codesign', '-d', '--verbose=4', app],
                                     ['/usr/bin/codesign', '--verify', '--strict', cli],['/usr/bin/codesign', '-d', '--verbose=4', cli]])
        def invalid_cli_tool(argv, **kwargs):
            if argv[:3] == ['/usr/bin/codesign', '--verify', '--strict'] and str(argv[-1]).endswith('/photocraft-cli'):
                raise s.subprocess.CalledProcessError(1, argv)
            return tool(argv, **kwargs)
        with patch.object(s.u,'verify_archive',return_value={}), patch.object(s,'command',side_effect=invalid_cli_tool), \
             patch.object(s.subprocess,'run',side_effect=system), self.assertRaises(s.subprocess.CalledProcessError):
            s.mac_verify(self.archive,'v',{},{'NIGHTLY_APPLE_TEAM_ID':'ABCDE12345'},self.root/'unsigned-cli')
        link=self.root/'mac-link'; link.symlink_to(self.root,target_is_directory=True)
        with patch.object(s.u,'verify_archive',return_value={}),patch.object(s,'command',side_effect=AssertionError('no tool')),\
             self.assertRaises(ValueError):
            s.mac_verify(self.archive,'v',{},{'NIGHTLY_APPLE_TEAM_ID':'ABCDE12345'},link/'payload')

    def test_real_sign_cli_refuses_backend_unsigned_noop(self):
        # Final-byte change is mandatory even if a mocked backend claims success.
        source=self.root/'source'; source.mkdir()
        (source/'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.0.0"\n')
        args=['fixture','sign','--platform','windows-x86_64','--source',str(source),
              '--registry',str(ROOT/'nightly-apps.json'),'--version',self.case.prepared['version'],
              '--identity-directory',str(self.identity),'--identity-sha256',self.ih,
              '--archive',str(self.archive),'--unsigned-sha256',self.unsigned,'--asset',self.asset,
              '--output',str(self.root/'signed'/self.asset),'--receipt-directory',str(self.root/'noop-receipt')]
        def fake(source,archive,output,env,version):
            output.write_bytes(Path(archive).read_bytes()); return env['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT']
        with patch.object(sys,'argv',args),patch.dict(os.environ,self.env,clear=True),\
             patch.object(s,'sign_windows',side_effect=fake),self.assertRaises(SystemExit) as error: s.main()
        self.assertEqual(error.exception.code,1); self.assertFalse((self.root/'noop-receipt').exists())


    def test_linux_detached_route_uses_reviewed_key_and_existing_asset_names(self):
        source=self.root/'source'; (source/'.github').mkdir(parents=True)
        (source/'.github/nightly-linux-signing-key.asc').write_text('synthetic public key, not a real key')
        archive=self.root/'photocraft-fixture-linux-x86_64-nightly.tar.gz'; archive.write_bytes(b'synthetic tar, never extracted')
        output=self.root/'linux-signed'/archive.name; output.parent.mkdir()
        fingerprint='A'*40; calls=[]
        def fake(argv,**kwargs):
            calls.append([str(x) for x in argv])
            if '--list-keys' in argv: return 'pub:u:255:22:fixture:0:0:::::\nfpr:::::::::'+fingerprint+':\n'
            if '--detach-sign' in argv:
                Path(argv[argv.index('-o')+1]).write_text('-----BEGIN PGP SIGNATURE-----\nsynthetic, not real signing\n-----END PGP SIGNATURE-----\n')
            if str(argv[0])=='/usr/bin/gpgv':
                return ('[GNUPG:] NEWSIG\n[GNUPG:] GOODSIG 0123456789ABCDEF fixture\n'
                        '[GNUPG:] VALIDSIG '+'B'*40+' 2026-11-23 1 0 4 0 22 10 00 '+fingerprint+'\n')
            if '--armor' in argv and '--export' in argv: return 'synthetic public key'
            return ''
        completed=s.subprocess.CompletedProcess(['mock'],0,b'binary public fixture',b'')
        with patch.object(s,'command',side_effect=fake),patch.object(s.subprocess,'run',return_value=completed):
            result=s.sign_linux(source,archive,output,{**self.env,'LINUX_SIGNING_KEY':'synthetic secret, not real credentials','NIGHTLY_LINUX_SIGNING_FINGERPRINT':fingerprint})
        self.assertEqual(result,fingerprint)
        self.assertEqual(s.sha(output),s.sha(archive)) # Detached signing does not change tar.gz.
        self.assertTrue(Path(str(output)+'.asc').is_file())
        self.assertTrue((output.parent/'release-signing-key.asc').is_file())
        self.assertTrue(any(argv[0]=='/usr/bin/gpgv' for argv in calls))
        self.assertTrue(any('--pinentry-mode' in argv and '--armor' in argv and '--detach-sign' in argv for argv in calls))
        self.assertTrue(all(argv[0] in ('/usr/bin/gpg','/usr/bin/gpgv','/usr/bin/gpgconf') for argv in calls))
        stopped=[argv[2] for argv in calls if argv[0]=='/usr/bin/gpgconf' and argv[3:]==['--kill','all']]
        self.assertTrue(any(path.endswith('/secret') for path in stopped))  # The agent that held the key is stopped.

    def test_linux_signature_and_public_key_bytes_are_bound_and_rechecked(self):
        package=self.root/'signed'; package.mkdir(); asset='photocraft-fixture-linux-x86_64-nightly.tar.gz'
        (package/asset).write_bytes(b'synthetic package'); (package/(asset+'.asc')).write_text('fixture signature')
        (package/'release-signing-key.asc').write_text('fixture public key')
        support={name:{'size':(package/name).stat().st_size,'sha256':s.sha(package/name)} for name in (asset+'.asc','release-signing-key.asc')}
        data=s.receipt_data('linux-x86_64',asset,self.ih,s.sha(package/asset),s.sha(package/asset),'A'*40,self.env,support)
        for name in (asset+'.asc','release-signing-key.asc'):
            original=(package/name).read_bytes(); (package/name).write_text('replaced')
            with self.subTest(name=name),patch.object(s,'command',side_effect=AssertionError('native tools forbidden before hash check')),self.assertRaisesRegex(ValueError,'support differs'):
                s.verify_package(package,data,self.root,self.env)
            (package/name).write_bytes(original)
        with patch.object(s,'command',side_effect=AssertionError('process forbidden')),self.assertRaisesRegex(ValueError,'missing actual'):
            s.verify_package(package,data,self.root,self.env)

    def test_mac_system_verification_requires_developer_id_team_runtime_timestamp_and_staple(self):
        archive=self.root/'mac.zip'; archive.write_bytes(b'synthetic zip')
        details=('Identifier=ai.storyteller.photocraft.nightly\nAuthority=Developer ID Application: Fixture\nTeamIdentifier=ABCDEFGHIJ\n'
                 'Timestamp=Fixture\nCodeDirectory v=20500 flags=0x10000(runtime) hashes=fixture\n')
        gatekeeper='/x/PhotoCraft Nightly.app: accepted\nsource=Notarized Developer ID\norigin=Developer ID Application: Fixture (ABCDEFGHIJ)\n'
        def process(argv,**kw):
            return 'arm64' if str(argv[0])=='/usr/bin/lipo' else ''
        def system(codesign,spctl):
            def run(argv,**kw):
                return s.subprocess.CompletedProcess(argv,0,(spctl if argv[0]=='/usr/sbin/spctl' else codesign).encode(),b'')
            return run
        env={**self.env,'NIGHTLY_APPLE_TEAM_ID':'ABCDEFGHIJ'}
        for index,bad in enumerate((details.replace('Developer ID Application:','Ad Hoc:'),details.replace('ABCDEFGHIJ','OTHERTEAM1'),
                                    details.replace('Timestamp=Fixture\n',''),details.replace('(runtime)','(adhoc)'),
                                    details.replace('photocraft.nightly','photocraft'),details.replace('Identifier=ai.storyteller.photocraft.nightly\n',''))):
            with self.subTest(index=index),patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=process),\
                 patch.object(s.subprocess,'run',side_effect=system(bad,gatekeeper)),self.assertRaisesRegex(ValueError,'Developer ID'):
                s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/f'mac-payload{index}')
        # Exit 0 from spctl alone is not enough: Gatekeeper must say notarized, from the reviewed team.
        for index,bad in enumerate((gatekeeper.replace('Notarized Developer ID','Developer ID'),gatekeeper.replace('(ABCDEFGHIJ)','(OTHERTEAM1)'),
                                    gatekeeper.replace(': accepted',': rejected'),'')):
            with self.subTest(gatekeeper=index),patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=process),\
                 patch.object(s.subprocess,'run',side_effect=system(details,bad)),self.assertRaisesRegex(ValueError,'Gatekeeper'):
                s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/f'mac-gatekeeper{index}')
        with patch.object(s.u,'verify_archive'),patch.object(s,'command',side_effect=process) as tools,\
             patch.object(s.subprocess,'run',side_effect=system(details,gatekeeper)) as system_tools:
            self.assertEqual(s.mac_verify(archive,self.case.prepared['version'],{},env,self.root/'mac-payload'),'ABCDEFGHIJ')
        self.assertEqual([call.args[0][0] for call in system_tools.call_args_list],['/usr/bin/codesign','/usr/sbin/spctl'])
        commands=[call.args[0] for call in tools.call_args_list]
        self.assertIn('--noextattr',commands[0]); self.assertIn('--norsrc',commands[0])
        self.assertTrue(any('stapler' in argv and 'validate' in argv for argv in commands))
        self.assertFalse(any(Path(str(argv[0])).name=='PhotoCraft' for argv in commands))


class SigningWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.windows=(ROOT/'.github/workflows/nightly-windows.yml').read_text()
        self.main=(ROOT/'.github/workflows/nightly.yml').read_text()
        self.unix=(ROOT/'.github/workflows/nightly-unix.yml').read_text()
        self.sign_unix=(ROOT/'.github/workflows/nightly-signing-unix.yml').read_text()

    def test_windows_compile_job_has_no_secrets_environment_or_signing_credentials(self):
        build=self.windows.split('  build:\n',1)[1].split('\n  # Fresh runner:',1)[0]
        self.assertNotIn('secrets.',build); self.assertNotIn('environment:',build)
        self.assertIn('-Nightly -BuildOnly',build); self.assertIn('.unsigned.zip',build)
        config=self.windows.split('  signing-config:',1)[1].split('  git-sources:',1)[0]
        self.assertIn("secrets.WINDOWS_CERTIFICATE != ''",config)
        self.assertNotIn('${{ secrets.WINDOWS_CERTIFICATE }}',config)
        self.assertIn('needs: signing-config',self.windows)

    def assert_protected_signer(self,source,job):
        block=re.split(r'\n  [A-Za-z0-9_-]+:\n',source.split('  '+job+':\n',1)[1],maxsplit=1)[0]
        self.assertIn('environment: nightly-signing',block)
        for guard in ("github.repository == 'storytold/photocraft'","github.ref == 'refs/heads/main'",
                      "github.event_name == 'schedule'","github.event_name == 'workflow_dispatch'"):
            self.assertIn(guard,block)
        self.assertNotIn('cargo build',block); self.assertNotIn('nightly_smoke.py',block)
        self.assertNotIn('secrets: inherit',block)
        self.assertIn('job.workflow_sha',block); self.assertIn('digest-mismatch: error',block)

    def test_clean_signer_uses_protected_environment_and_literal_trust_guard(self):
        for source,jobs in ((self.windows,('windows',)),(self.sign_unix,('linux','macos'))):
            for job in jobs:
                with self.subTest(job=job): self.assert_protected_signer(source,job)

    def test_linux_cannot_borrow_the_macos_protected_environment(self):
        mutated=self.sign_unix.replace('    environment: nightly-signing\n','',1)
        self.assertIn('environment: nightly-signing',mutated) # macOS still has it.
        with self.assertRaises(AssertionError): self.assert_protected_signer(mutated,'linux')

    def test_actual_secret_values_are_only_scoped_to_signing_steps(self):
        for source in (self.windows,self.sign_unix):
            for step in source.split('      - name:')[1:]:
                if re_secret_value(step):
                    self.assertTrue('id: sign' in step,'actual secrets outside isolated signing step')

    def test_final_signed_hash_and_receipt_rechecked_at_all_publish_boundaries(self):
        # Windows: stage, attest, publish. macOS: stage. Linux: stage receipt, then receipt plus
        # gpgv package recheck against reviewed source (main-route attestation/publication stay off).
        self.assertEqual(self.main.count('nightly_signing.py verify-receipt'),6)
        self.assertEqual(self.main.count('verify-receipt --platform macos-aarch64'),1)
        self.assertEqual(self.main.count('verify-receipt --platform linux-x86_64'),2)
        self.assertEqual(self.main.count('--package-directory .nightly-build-linux-x86_64 --source .'),1)
        self.assertEqual(self.main.count('artifact-ids: ${{ needs.build-linux.outputs.receipt-artifact-id }}'),1)
        self.assertEqual(self.main.count('artifact-ids: ${{ needs.build-macos.outputs.receipt-artifact-id }}'),1)
        self.assertEqual(self.main.count('artifact-ids: ${{ needs.build-windows.outputs.receipt-artifact-id }}'),3)
        self.assertIn('ZIP_SHA256: ${{ needs.build-windows.outputs.zip-sha256 }}',self.main)
        self.assertIn('UNSIGNED_SHA256: ${{ needs.build-windows.outputs.unsigned-sha256 }}',self.main)
        signer=self.windows.split('  windows:\n',1)[1]
        self.assertLess(signer.index('nightly_signing.py sign'),signer.index('seal --kind zip'))
        self.assertIn('path: .nightly-signed/',signer)

    def test_unix_native_guards_publish_and_attestation_remain_literal_off(self):
        for job in ('attest-nightly','publish-nightly'):
            self.assertIn('if: ${{ false }}',self.main.split('  '+job+':\n',1)[1].split('    needs:',1)[0])
        # Linux and macOS run only when the app caller opts in to production signing.
        for job in ('build-linux','build-macos'):
            self.assertIn("if: needs.identity.outputs.ready == 'true' && needs.identity.outputs.build == 'true' && inputs.production-signing == true",
                          self.main.split('  '+job+':\n',1)[1].split('    uses:',1)[0])
        for job,platform in (('linux','linux-x86_64'),('linux-signing-config','linux-x86_64'),('sign-linux','linux-x86_64'),
                             ('macos','macos-aarch64'),('macos-signing-config','macos-aarch64'),('sign-macos','macos-aarch64')):
            block=self.unix.split('  '+job+':\n',1)[1].split('    steps:',1)[0].split('    uses:',1)[0]
            self.assertNotIn('${{ false }}',block)
            self.assertIn('inputs.production-signing == true',block)
            self.assertIn("inputs.platform == '"+platform+"'",block)
        self.assertIn('nightly_signing.py producer-adapter --platform macos-aarch64',self.unix)
        self.assertIn('nightly_signing.py adapter --platform macos-aarch64',self.sign_unix)
        self.assertNotIn('schedule:',self.main)

    def test_public_signer_identities_are_reviewed_caller_source_never_repository_variables(self):
        for name in ('nightly.yml','nightly-windows.yml','nightly-unix.yml','nightly-signing-unix.yml','nightly-release.yml','nightly-unsigned.yml'):
            source=(ROOT/'.github/workflows'/name).read_text()
            self.assertNotIn('vars.NIGHTLY_APPLE_TEAM_ID',source)
            self.assertNotIn('vars.NIGHTLY_WINDOWS_PUBLISHER_SUBJECT',source)
            self.assertNotIn('vars.NIGHTLY_LINUX_SIGNING_FINGERPRINT',source)
        # Linux: reviewed caller input threaded to the presence check, the signer and the stage recheck.
        self.assertIn('linux-signing-fingerprint: ${{ inputs.linux-signing-fingerprint }}',self.main.split('  build-linux:\n',1)[1].split('  build-macos:\n',1)[0])
        self.assertIn('NIGHTLY_LINUX_SIGNING_FINGERPRINT: ${{ inputs.linux-signing-fingerprint }}',self.main.split('  stage-nightly:\n',1)[1])
        self.assertIn('FINGERPRINT: ${{ inputs.linux-signing-fingerprint }}',self.unix.split('  linux-signing-config:\n',1)[1].split('  macos-signing-config:\n',1)[0])
        self.assertIn('linux-signing-fingerprint: ${{ inputs.linux-signing-fingerprint }}',self.unix.split('  sign-linux:\n',1)[1].split('  sign-macos:\n',1)[0])
        self.assertIn('NIGHTLY_LINUX_SIGNING_FINGERPRINT: ${{ inputs.linux-signing-fingerprint }}',self.sign_unix.split('  linux:\n',1)[1].split('  macos:\n',1)[0])
        self.assertIn('linux-signing-fingerprint: 2B76741B414AAD6CD33E631213A005C0B9D7C3ED',(ROOT/'examples/photocraft-nightly.yml').read_text())
        # Windows: caller input threaded to the signer, its presence check and every main-route recheck.
        self.assertEqual(self.main.count('NIGHTLY_WINDOWS_PUBLISHER_SUBJECT: ${{ inputs.windows-publisher-subject }}'),3)
        self.assertIn('windows-publisher-subject: ${{ inputs.windows-publisher-subject }}',self.main.split('  build-windows:\n',1)[1].split('  build-linux:\n',1)[0])
        self.assertIn('PUBLISHER: ${{ inputs.windows-publisher-subject }}',self.windows)
        self.assertIn('NIGHTLY_WINDOWS_PUBLISHER_SUBJECT: ${{ inputs.windows-publisher-subject }}',self.windows)
        self.assertIn('NIGHTLY_APPLE_TEAM_ID: ${{ inputs.apple-team-id }}',self.main)
        self.assertIn('apple-team-id: ${{ inputs.apple-team-id }}',self.main.split('  build-macos:\n',1)[1].split('  status:\n',1)[0])
        self.assertIn('TEAM: ${{ inputs.apple-team-id }}',self.unix.split('  macos-signing-config:\n',1)[1])
        self.assertIn('apple-team-id: ${{ inputs.apple-team-id }}',self.unix.split('  sign-macos:\n',1)[1])
        self.assertIn('NIGHTLY_APPLE_TEAM_ID: ${{ inputs.apple-team-id }}',self.sign_unix.split('  macos:\n',1)[1])
        caller=(ROOT/'examples/photocraft-nightly.yml').read_text()
        self.assertIn('apple-team-id: REVIEWED_STABLE_APPLE_TEAM_ID_REQUIRED',caller)
        self.assertIn('windows-publisher-subject: REVIEWED_STABLE_WINDOWS_PUBLISHER_SUBJECT_REQUIRED',caller)


    def test_pending_metadata_is_optional_and_resolved_once(self):
        self.assertIsNone(s.pending_metadata(None)); self.assertIsNone(s.pending_metadata(''))
        pending = ROOT/'nightly-unix-pending.json'
        self.assertEqual(s.pending_metadata(str(pending)), json.loads(pending.read_text()))
        source = (ROOT/'scripts/nightly_signing.py').read_text()
        # Both the inventory and the final Mac verification use the one resolved value.
        self.assertNotIn('n.bounded_json(args.pending)', source)
        self.assertEqual(source.count('pending = pending_metadata(args.pending)'), 1)
        self.assertIn("mac_verify(output, args.version, pending, os.environ", source)

    def test_required_app_signer_no_unsigned_fallback_and_no_leaf_pin(self):
        script=(ROOT/'scripts/nightly_signing_windows.ps1').read_text()
        self.assertIn('-Required -CheckOnly',script); self.assertIn('-Required -Files',script)
        self.assertIn("$Signature.Status -ne 'Valid'",script)
        self.assertIn('TimeStamperCertificate',script)
        self.assertIn('$Signature.SignerCertificate.Subject -cne $ExpectedPublisher',script)
        self.assertNotIn('& $Exe',script); self.assertNotIn('Thumbprint -',script)


@unittest.skipUnless(shutil.which('pwsh'), 'requires PowerShell')
class WindowsAdapterExitTests(unittest.TestCase):
    def run_wrapper(self, *, check='return', sign='return'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root/'gridcraft.exe').write_bytes(b'not a signed PE')
            adapter = root/'sign.ps1'
            adapter.write_text("""param([switch]$Required, [switch]$CheckOnly, [string[]]$Files)
if (-not $Required) { throw 'required switch missing' }
if ($CheckOnly) { $phase = 'check'; $outcome = $env:FIXTURE_CHECK }
else { $phase = 'sign'; $outcome = $env:FIXTURE_SIGN }
Add-Content -LiteralPath (Join-Path $PSScriptRoot 'phases') -Value $phase
if ($outcome -eq 'exit') { exit 17 }
if ($outcome -eq 'throw') { throw "fixture $phase error" }
# A PowerShell script may return normally without running a native process.
return
""", encoding='utf-8')
            script = ROOT/'scripts/nightly_signing_windows.ps1'
            env = {**s.verification_env(), **dict.fromkeys(s.AZURE_SECRETS, 'not-a-real-credential'),
                   'FIXTURE_CHECK': check, 'FIXTURE_SIGN': sign}
            result = subprocess.run(['pwsh', '-NoProfile', '-File', str(script), '-Mode', 'sign',
                                     '-Root', str(root), '-Signer', str(adapter),
                                     '-ExpectedPublisher', 'CN=Fixture Publisher', '-ExpectedVersion', '0.0.0-test',
                                     '-ExeName', 'gridcraft.exe', '-ProductName', 'GridCraft Nightly'],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding='utf-8', errors='replace', timeout=30)
            return result, (root/'phases').read_text().splitlines()

    def test_normal_returns_reach_mandatory_verification(self):
        result, phases = self.run_wrapper()
        self.assertEqual(phases, ['check', 'sign'], result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('signed PE lost exact nightly ProductName/ProductVersion', result.stdout)

    def test_signer_exit_or_exception_refuses_in_each_phase(self):
        cases = (
            ('exit', 'return', ['check'], 'required app signing configuration preflight failed'),
            ('throw', 'return', ['check'], 'fixture check error'),
            ('return', 'exit', ['check', 'sign'], 'app signing backend failed'),
            ('return', 'throw', ['check', 'sign'], 'fixture sign error'),
        )
        for check, sign, expected_phases, message in cases:
            with self.subTest(check=check, sign=sign):
                result, phases = self.run_wrapper(check=check, sign=sign)
                self.assertEqual(phases, expected_phases, result.stdout)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout)


def re_secret_value(text):
    import re
    return bool(re.search(r'\$\{\{ secrets\.[A-Z_]+ \}\}',text))


if __name__=='__main__': unittest.main()
