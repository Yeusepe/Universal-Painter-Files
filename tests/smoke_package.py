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
from engine.archive import FORMAT, Archive  # noqa: E402
from lib import updater  # noqa: E402
from painter_images import flat, smooth, tiled  # noqa: E402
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
        datasets = {settings.DATASET: settings_bytes(), "resources/light.image": flat("RGBA16F", smooth(300, 200, 4)),
                    "resources/map.image": tiled("LUM16", smooth(300, 200, 1)[..., 0] ** 2, [(0, 0, 200, 300, 0)])}
        for project in projects:
            with h5py.File(project, "w") as file:
                for name, data in datasets.items():
                    file[name] = np.frombuffer(data, "u1")
        print(run("batch", base, "--workers", 2))
        archives = [project.with_suffix(".uspp") for project in projects]
        assert all(path.exists() for path in projects + archives)
        assert '"supported": true' in run("plan", "--uspp", archives[0], "--target", "10")
        run("build", "--uspp", archives[0], "--target", "10", "-o", base / "old.spp")
        with h5py.File(base / "old.spp") as file:
            assert settings.read_version(file[settings.DATASET][()].tobytes())["major"] == 10
        with Archive(archives[0]) as archive:
            assert archive.format == FORMAT and archive.image("resources/light.image"), "the images were not made smaller"
        run("build", "--uspp", archives[0], "--target", "12.1", "-o", base / "same.spp")
        with h5py.File(base / "same.spp") as file:
            assert all(file[name][()].tobytes() == data for name, data in datasets.items())
        print(run("batch", projects[0], "--overwrite", "--recycle-sources"))
        assert archives[0].exists() and not projects[0].exists() and projects[1].exists()
    print("the package works")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1])
