"""Tries the plugin's ZIP the way a user gets it: python tests/smoke_package.py ZIP. Moves small test files to the Trash."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "spp_downgrader"), str(ROOT / "universal_spp_plugin")]
from engine import settings  # noqa: E402
from lib import updater  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402


def main(package):
    with tempfile.TemporaryDirectory(prefix="uspp-smoke-") as folder:
        base = Path(folder)
        plugin = base / "plugins/universal_spp_plugin"
        plugin.mkdir(parents=True)
        updater.install_zip(package, plugin_root=plugin)
        tool = next((plugin / "bin/uspp_tool").glob("uspp_tool*"))
        clean = {name: value for name, value in os.environ.items() if not name.startswith(("PYTHON", "USPP_", "SPP_"))}

        def run(*arguments):
            result = subprocess.run([str(tool), *map(str, arguments)], env=clean, capture_output=True, encoding="utf-8", timeout=120)
            assert result.returncode == 0, result.stdout + result.stderr
            return result.stdout

        projects = [base / f"uspp smoke test {number} プロ.spp" for number in range(3)]
        for project in projects:
            with h5py.File(project, "w") as file:
                file.create_dataset(settings.DATASET, data=np.frombuffer(settings_bytes(), "u1"))
        print(run("batch", base, "--workers", 2))
        archives = [project.with_suffix(".uspp") for project in projects]
        assert all(path.exists() for path in projects + archives)
        assert '"supported": true' in run("plan", "--uspp", archives[0], "--target", "10")
        run("build", "--uspp", archives[0], "--target", "10", "-o", base / "old.spp")
        with h5py.File(base / "old.spp") as file:
            assert settings.read_version(file[settings.DATASET][()].tobytes())["major"] == 10
        print(run("batch", projects[0], "--overwrite", "--recycle-sources"))
        assert archives[0].exists() and not projects[0].exists() and projects[1].exists()
    print("the package works")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1])
