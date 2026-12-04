"""Windows-only probe regression: python deploy/hapi/test_scan_agents.py.

Set POWERSHELL_EXE to also test a particular PowerShell 7 installation.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


class ScanTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows executable fixtures')
    def test_version_timeout_and_credential_isolation(self):
        csc = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
        if not csc.is_file():
            self.skipTest('Windows .NET compiler unavailable')
        engines = {shutil.which('powershell'), os.environ.get('POWERSHELL_EXE') or shutil.which('pwsh')} - {None}
        for engine in sorted(engines):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory(prefix="fanxin scan '& %!-") as tmp:
                folder = Path(tmp)
                source = folder / 'fixture.cs'
                source.write_text('''using System;using System.IO;using System.Diagnostics;using System.Threading;
class Fixture {static int Main(){
 if(Environment.GetEnvironmentVariable("CLI_API_TOKEN")!=null||Environment.GetEnvironmentVariable("GEMINI_API_KEY")!=null)return 77;
 string name=Path.GetFileNameWithoutExtension(System.Reflection.Assembly.GetEntryAssembly().Location);
 if(name=="agy"){File.WriteAllText(Environment.GetEnvironmentVariable("FAKE_PID_FILE"),Process.GetCurrentProcess().Id.ToString());Thread.Sleep(20000);}
 Console.WriteLine(name=="dsh"?"private-banner-fixture":"codex-cli 9.8.7");return 0;}}
''', encoding='utf-8')
                subprocess.run([str(csc), '/nologo', '/out:' + str(folder / 'codex.exe'), str(source)], check=True, capture_output=True)
                shutil.copyfile(folder / 'codex.exe', folder / 'dsh.exe')
                (folder / 'nested').mkdir()
                shutil.copyfile(folder / 'codex.exe', folder / 'nested/agy.exe')
                (folder / 'agy.cmd').write_text('@echo off\r\n"%~dp0nested\\agy.exe" %*\r\n', encoding='ascii')
                result = folder / 'results.json'
                pidfile = folder / 'probe.pid'
                script = Path(__file__).resolve().with_name('Scan-Agents.ps1')
                quote = lambda p: str(p).replace("'", "''")
                wrapper = folder / 'run.ps1'
                wrapper.write_text(f'''$ErrorActionPreference='Stop'
$env:PATH='{quote(folder)};{quote(Path(os.environ['WINDIR']) / 'System32')}'
$env:USERPROFILE='{quote(folder)}';$env:APPDATA='{quote(folder)}';$env:LOCALAPPDATA='{quote(folder)}'
$env:CLI_API_TOKEN='fixture-token';$env:GEMINI_API_KEY='fixture-key';$env:FAKE_PID_FILE='{quote(pidfile)}'
$entries=@(& '{quote(script)}')
$entries|ConvertTo-Json -Depth 4|Set-Content -LiteralPath '{quote(result)}' -Encoding UTF8
if($env:CLI_API_TOKEN -ne 'fixture-token' -or $env:GEMINI_API_KEY -ne 'fixture-key'){{throw 'Environment not restored'}}
$owned=Get-Process -Id ([int](Get-Content -LiteralPath '{quote(pidfile)}')) -ErrorAction SilentlyContinue
if($owned){{if($owned.Path -ne '{quote(folder / 'nested/agy.exe')}'){{throw 'Unexpected test process identity'}};$owned.Kill();throw 'Version probe child remained alive'}}
''', encoding='utf-8-sig')
                started = time.monotonic()
                run = subprocess.run([engine, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(wrapper)], capture_output=True, timeout=25)
                self.assertEqual(run.returncode, 0, run.stderr.decode(errors='replace')[-900:])
                self.assertLess(time.monotonic() - started, 15, 'Probe waited for a sleeping child instead of cancelling it')
                data = json.loads(result.read_text(encoding='utf-8-sig'))
                entries = {entry['agent']: entry for entry in data}
                self.assertEqual(len(entries), 10)
                self.assertEqual(entries['codex']['version'], '9.8.7')
                self.assertEqual(entries['agy']['version_status'], 'timeout')
                self.assertEqual(entries['dsh']['version_status'], 'unknown')
                self.assertEqual(entries['dsh']['version'], '')
                self.assertFalse(entries['claude']['found'])
                self.assertNotIn('private-banner-fixture', json.dumps(data))


if __name__ == '__main__':
    unittest.main()
