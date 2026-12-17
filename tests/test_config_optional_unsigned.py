"""Regression: optional unsigned settings left undefined must not log errors.

A fresh installer-generated urfd.ini does not set [YSF] RegistrationID.
CConfigure records that optional key as null, and YSF start-up then logged
"ERROR: GetUnsigned(): 'ysfrefdbid' is not an unsigned value". This test
builds the real Configure.cpp against a small harness and loads the
installer's own fresh configuration.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'source' / 'reflector'
sys.path.insert(0, str(ROOT / 'installer'))
import configure  # noqa: E402

HARNESS = r'''
#include <iostream>
#include <sstream>
#include "Configure.h"
#include "JsonKeys.h"

extern SJsonKeys g_Keys;
CConfigure g_Configure;

int main(int argc, char *argv[])
{
	if (argc != 2)
		return 2;
	if (g_Configure.ReadData(argv[1]))
		return 3;
	std::stringstream captured;
	auto *previous = std::cerr.rdbuf(captured.rdbuf());
	const unsigned id = g_Configure.GetUnsigned(g_Keys.ysf.ysfreflectordb.id);
	const std::string name = g_Configure.GetString(g_Keys.ysf.ysfreflectordb.name);
	std::cerr.rdbuf(previous);
	std::cout << "id=" << id << " name=[" << name << "]" << std::endl;
	std::cout << "stderr=[" << captured.str() << "]" << std::endl;
	return captured.str().empty() ? 0 : 4;
}
'''


def include_flags():
    """Header search paths; URFD_TEST_INCLUDE adds unpacked dev headers."""
    flags = []
    for path in os.environ.get('URFD_TEST_INCLUDE', '').split(os.pathsep):
        if path:
            flags.append('-I' + path)
    return flags


def toolchain_ready():
    if not shutil.which('g++'):
        return False
    probe = '#include <nlohmann/json.hpp>\n#include <curl/curl.h>\nint main(){}\n'
    result = subprocess.run(['g++', '-std=c++17', '-x', 'c++', '-fsyntax-only', '-'] + include_flags(),
                            input=probe, text=True, capture_output=True)
    return result.returncode == 0


@unittest.skipUnless(toolchain_ready(), 'g++ with nlohmann/json and libcurl headers is required')
class OptionalUnsignedSettingTest(unittest.TestCase):
    def build(self, work):
        harness = work / 'harness.cpp'
        harness.write_text(HARNESS)
        exe = work / 'harness'
        base = ['g++', '-std=c++17', '-W', '-Werror', '-DINICHECK', '-DNO_DHT', '-I', str(SRC)] + include_flags()
        objects = []
        for name, extra in (('Configure.cpp', ['-Dmain=urfd_inicheck_main']),
                            ('CurlGet.cpp', []), ('ExternalIp.cpp', []), (str(harness), [])):
            source = Path(name) if os.path.isabs(name) else SRC / name
            obj = work / (Path(name).stem + '.o')
            subprocess.run(base + extra + ['-c', str(source), '-o', str(obj)], check=True)
            objects.append(str(obj))
        libcurl = ['-lcurl']
        if not any(Path(d, 'libcurl.so').exists() for d in ('/usr/lib/x86_64-linux-gnu', '/usr/lib', '/usr/lib64')):
            libcurl = ['-l:libcurl.so.4']
        subprocess.run(['g++'] + objects + ['-o', str(exe)] + libcurl, check=True)
        return exe

    def test_fresh_ysf_config_without_registration_id_logs_no_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            data = work / 'data'
            data.mkdir()
            ini = work / 'urfd.ini'
            files = configure.generate('URF999', 'https://urf999.example.org', modules='ABC',
                                       protocols=('M17', 'YSF', 'MMDVM'), external='192.0.2.10',
                                       data_dir=str(data))
            text = files['urfd.ini']
            self.assertIn('[YSF]', text)
            self.assertNotIn('RegistrationID', text)
            for name, content in files.items():
                if name.endswith('.ini') or name.endswith('.json'):
                    continue
                (data / name).write_text(content)
            ini.write_text(text)
            exe = self.build(work)
            result = subprocess.run([str(exe), str(ini)], text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('id=0 name=[]', result.stdout)
            self.assertNotIn('GetUnsigned', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
