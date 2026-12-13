"""Install a built wheel in a clean environment: python test_installation.py "dist/*.whl"."""
import glob
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv

if __package__:
    from .embedded_fixtures import embedded_archive
else:
    from embedded_fixtures import embedded_archive

SCRIPT = """
import sys, uspp
assert 'site-packages' in uspp.__file__, uspp.__file__
with uspp.open('source.uspp') as project:
    node = project.node('native/reference')
    node['note'] = 'kept'
    project.save('edited.uspp')
with uspp.open('edited.uspp') as project:
    assert project.node('native/reference')['note'] == 'kept'
assert not {'h5py', 'numpy', 'lz4', 'jsonschema'} & set(sys.modules)
try:
    uspp.image.decode(b'')
except uspp.USPPError as error:
    assert error.code == 'IMAGE_CODEC_REQUIRED'
else:
    raise AssertionError('images need the optional dependency')
"""


class WheelInstallationTests(unittest.TestCase):
    def test_wheel_works_without_the_checkout_or_optional_dependencies(self):
        wheel = os.environ.get("USPP_TEST_WHEEL")
        if not wheel:
            self.skipTest("Set USPP_TEST_WHEEL or run this file with a built wheel")
        with tempfile.TemporaryDirectory(prefix="uspp-wheel-") as directory:
            outside = Path(directory)
            venv.EnvBuilder(with_pip=True).create(outside / "python")
            python = outside / "python" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

            def run(*arguments):
                result = subprocess.run([python, "-I", *map(str, arguments)], cwd=outside, capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout
            run("-m", "pip", "install", Path(wheel).resolve())
            embedded_archive(outside, name="source.uspp")
            run("-c", SCRIPT)
            self.assertIn('"problems": []', run("-m", "uspp", "info", "source.uspp", "--verify"))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        matches = glob.glob(sys.argv.pop(1))
        if len(matches) != 1:
            raise SystemExit(f"Expected one wheel, found {len(matches)}")
        os.environ["USPP_TEST_WHEEL"] = matches[0]
    unittest.main()
