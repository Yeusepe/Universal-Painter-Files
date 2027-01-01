import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile


ROOT = Path(__file__).resolve().parents[1]
UPDATER_PATH = ROOT / "universal_spp_plugin" / "lib" / "updater.py"
SPEC = importlib.util.spec_from_file_location("uspp_plugin_lib", UPDATER_PATH.with_name("__init__.py"))
plugin_lib = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin_lib
SPEC.loader.exec_module(plugin_lib)
updater = importlib.import_module("uspp_plugin_lib.updater")


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in entries.items():
            z.writestr(name, content)


class VersionTests(unittest.TestCase):
    def test_compares_semver_tags(self):
        self.assertGreater(updater.compare_versions("v0.1.10", "0.1.9"), 0)
        self.assertEqual(updater.compare_versions("v0.1.7", "0.1.7"), 0)
        self.assertLess(updater.compare_versions("0.1.6", "0.1.7"), 0)

    def test_prerelease_development_and_postrelease_ordering(self):
        versions = ["0.1.16.dev1", "0.1.16-alpha.1", "0.1.16-beta.1", "0.1.16-rc.1", "0.1.16", "0.1.16.post1"]
        for left, right in zip(versions, versions[1:]):
            with self.subTest(left=left, right=right):
                self.assertLess(updater.compare_versions(left, right), 0)
        self.assertEqual(updater.compare_versions("v0.1.16", "0.1.16.0"), 0)
        with self.assertRaises(updater.UpdateError):
            updater.compare_versions("release-16-experimental", "0.1.16")


class ReleaseParsingTests(unittest.TestCase):
    def test_selects_latest_stable_by_version(self):
        releases = [
            {"tag_name": "v0.1.9", "draft": False, "prerelease": False},
            {"tag_name": "v0.2.0-beta.1", "draft": False, "prerelease": True},
            {"tag_name": "v0.1.10", "draft": False, "prerelease": False},
            {"tag_name": "v0.3.0", "draft": True, "prerelease": False},
        ]
        self.assertEqual(updater.release_version(updater.select_latest_release(releases)), "0.1.10")
        self.assertEqual(
            updater.release_version(updater.select_latest_release(releases, include_prereleases=True)),
            "0.2.0-beta.1",
        )

    def test_invalid_tags_are_skipped_and_final_beats_its_release_candidate(self):
        releases = [{"tag_name": tag} for tag in ("release-99-test", "v0.1.16-rc.1", "v0.1.16", "v0.1.17.dev1")]
        self.assertEqual(updater.release_version(updater.select_latest_release(releases)), "0.1.16")
        self.assertEqual(updater.release_version(updater.select_latest_release(releases, include_prereleases=True)), "0.1.17.dev1")
        self.assertEqual(updater.release_version(updater.select_latest_release(releases[:3], include_prereleases=True)), "0.1.16")
        self.assertIsNone(updater.select_latest_release([{"tag_name": "release-99-test"}]))

    def test_release_candidate_user_is_offered_the_final_update(self):
        release = {"tag_name": "v0.1.16", "assets": [{"name": updater.asset_name_for_version("0.1.16"),
            "browser_download_url": "https://example.test/final.zip", "digest": "sha256:" + "A" * 64}]}
        with mock.patch.object(updater.urllib.request, "urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(json.dumps([release]).encode("utf-8"))):
            self.assertEqual(updater.get_latest_update("0.1.16-rc.1").version, "0.1.16")
            self.assertIsNone(updater.get_latest_update("0.1.16"))

    def test_builds_update_info_with_checksum(self):
        sha = "A" * 64
        release = {
            "tag_name": "v0.1.8",
            "name": "Universal SPP v0.1.8",
            "html_url": "https://example.test/releases/v0.1.8",
            "body": f"{'B' * 64}  unrelated.zip\n{sha}  universal_spp_plugin-0.1.8.zip",
            "assets": [
                {"name": "unrelated.zip", "digest": "sha256:" + "B" * 64},
                {
                    "name": updater.asset_name_for_version("0.1.8"),
                    "browser_download_url": "https://example.test/plugin.zip",
                    "digest": "sha256:" + sha,
                }
            ],
        }
        info = updater.update_info_from_release(release)
        self.assertEqual(info.version, "0.1.8")
        self.assertEqual(info.asset_name, updater.asset_name_for_version("0.1.8"))
        self.assertEqual(info.sha256, sha.lower())

    def test_missing_or_invalid_selected_digest_never_uses_another_asset_or_release_text(self):
        name = updater.asset_name_for_version("0.1.8")
        for digest in (None, "", "sha256:short", "sha512:" + "A" * 64):
            with self.subTest(digest=digest), self.assertRaisesRegex(updater.UpdateError, "SHA-256 digest"):
                updater.update_info_from_release({"tag_name": "v0.1.8", "body": "A" * 64,
                    "assets": [{"name": "other.zip", "digest": "sha256:" + "A" * 64},
                               {"name": name, "browser_download_url": "https://example.test/plugin.zip", "digest": digest}]})

    def test_missing_release_asset_is_an_error(self):
        release = {"tag_name": "v0.1.8", "assets": []}
        with self.assertRaises(updater.UpdateError):
            updater.update_info_from_release(release)

    def test_latest_update_rejects_api_error_payload(self):
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=io.BytesIO(b'{"message":"rate limited"}')):
            with self.assertRaises(updater.UpdateError):
                updater.get_latest_update()


class SettingsTests(unittest.TestCase):
    def test_daily_check_throttling_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            settings = updater.load_settings(path)
            self.assertTrue(updater.should_auto_check(settings, now=100000))

            settings = updater.mark_checked(settings, path=path, now=100000)
            self.assertFalse(updater.should_auto_check(settings, now=100010))
            self.assertTrue(updater.should_auto_check(settings, now=100000 + updater.CHECK_INTERVAL_SECONDS))

            loaded = updater.load_settings(path)
            self.assertEqual(loaded["last_checked"], 100000)

    def test_disabled_auto_check_never_runs(self):
        settings = dict(updater.DEFAULT_SETTINGS)
        settings["auto_check_enabled"] = False
        self.assertFalse(updater.should_auto_check(settings, now=999999))

    def test_raster_settings_are_normalized_and_bounded(self):
        settings = updater._clean_settings({
            "raster_capture_enabled": 0,
            "raster_content_bit_depth": 16,
            "raster_padding": "INFINITE",
            "raster_budget_mb": 99999,
            "raster_evaluation_timeout_seconds": 1,
            "keep_failed_raster_captures": 0,
        })

        self.assertFalse(settings["raster_capture_enabled"])
        self.assertEqual(settings["raster_content_bit_depth"], "16")
        self.assertEqual(settings["raster_padding"], "infinite")
        self.assertEqual(settings["raster_budget_mb"], 4096)
        self.assertEqual(settings["raster_evaluation_timeout_seconds"], 5)
        self.assertFalse(settings["keep_failed_raster_captures"])

    def test_invalid_raster_choices_fall_back_to_defaults(self):
        settings = updater._clean_settings({
            "raster_content_bit_depth": "32",
            "raster_padding": "smear",
            "raster_budget_mb": "invalid",
            "raster_evaluation_timeout_seconds": "invalid",
        })

        self.assertEqual(settings["raster_content_bit_depth"], "source")
        self.assertEqual(settings["raster_padding"], "transparent")
        self.assertEqual(settings["raster_budget_mb"], 512)
        self.assertEqual(settings["raster_evaluation_timeout_seconds"], 30)


class ZipValidationTests(unittest.TestCase):
    def test_validates_good_zip_and_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "good.zip")
            make_zip(
                zip_path,
                {
                    "universal_spp_plugin/": "",
                    "universal_spp_plugin/lib/": "",
                    "universal_spp_plugin/__init__.py": "# plugin\n",
                    "universal_spp_plugin/lib/updater.py": "# updater\n",
                },
            )
            sha = updater.sha256_file(zip_path)
            self.assertTrue(updater.validate_update_zip(zip_path, sha))
            with self.assertRaises(updater.UpdateError):
                updater.validate_update_zip(zip_path, "0" * 64)

    def test_rejects_zip_missing_plugin_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "missing.zip")
            make_zip(zip_path, {"universal_spp_plugin/README.md": "readme\n"})
            with self.assertRaises(updater.UpdateError):
                updater.validate_update_zip(zip_path)

    def test_rejects_path_traversal_and_outside_paths(self):
        cases = [
            {"universal_spp_plugin/__init__.py": "", "universal_spp_plugin/../evil.txt": ""},
            {"universal_spp_plugin/__init__.py": "", "evil.txt": ""},
            {"universal_spp_plugin/__init__.py": "", "C:/evil.txt": ""},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, entries in enumerate(cases):
                zip_path = os.path.join(tmp, f"bad-{idx}.zip")
                make_zip(zip_path, entries)
                with self.assertRaises(updater.UpdateError):
                    updater.validate_update_zip(zip_path)


class PlatformTests(unittest.TestCase):
    def test_every_kind_of_computer_has_its_own_package(self):
        for system, machine, suffix in (("Windows", "AMD64", ""), ("Darwin", "arm64", "-macos-arm64"),
                                        ("Darwin", "x86_64", "-macos-x64"), ("Linux", "x86_64", "-linux-x64")):
            with self.subTest(system=system, machine=machine), \
                    mock.patch.object(updater.platform, "system", return_value=system), \
                    mock.patch.object(updater.platform, "machine", return_value=machine):
                self.assertEqual(updater.asset_name_for_version("v1.2.3"), f"universal_spp_plugin-1.2.3{suffix}.zip")

    @unittest.skipIf(os.name == "nt", "Windows has no such permission")
    def test_programs_can_be_started_after_an_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            program = zipfile.ZipInfo("universal_spp_plugin/bin/uspp_tool/uspp_tool")
            program.external_attr = 0o100755 << 16
            with zipfile.ZipFile(Path(tmp, "update.zip"), "w") as archive:
                archive.writestr(program, "#!/bin/sh\n")
                archive.writestr("universal_spp_plugin/__init__.py", "")
            updater.safe_extract(Path(tmp, "update.zip"), tmp)
            self.assertTrue(os.access(Path(tmp, program.filename), os.X_OK))
            self.assertFalse(os.access(Path(tmp, "universal_spp_plugin/__init__.py"), os.X_OK))


class InstallTests(unittest.TestCase):
    def test_interrupted_replacement_restores_original_or_retains_its_backup(self):
        for interrupted in ("install", "rollback"):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "universal_spp_plugin"
                root.mkdir()
                (root / "__init__.py").write_bytes(b"original plugin")
                archive = Path(tmp) / "update.zip"
                make_zip(archive, {"universal_spp_plugin/__init__.py": b"new plugin"})
                copies = []
                def copy(source, destination):
                    copies.append(source)
                    if len(copies) == 2:
                        if interrupted == "install":
                            raise KeyboardInterrupt()
                        raise OSError("replacement failed")
                    if len(copies) == 3 and interrupted == "rollback":
                        raise KeyboardInterrupt()
                    return shutil.copytree(source, destination)
                expected = KeyboardInterrupt if interrupted == "install" else updater.UpdateError
                with self.assertRaises(expected):
                    updater.install_zip(archive, plugin_root=root, temp_dir=tmp, copytree_func=copy)
                if interrupted == "install":
                    self.assertEqual((root / "__init__.py").read_bytes(), b"original plugin")
                    self.assertEqual(list(Path(tmp).glob("uspp_plugin_backup_*")), [])
                else:
                    backup = next(Path(tmp).glob("uspp_plugin_backup_*/universal_spp_plugin"))
                    self.assertEqual((backup / "__init__.py").read_bytes(), b"original plugin")
                self.assertEqual(list(Path(tmp).glob("uspp_update_install_*")), [])

    def test_packaged_updater_uses_bundled_parser_without_site_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            installed = base / "universal_spp_plugin"
            installed.mkdir()
            (installed / "__init__.py").write_text("# original\n", encoding="utf-8")
            archive = base / "plugin.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
                for path in UPDATER_PATH.parents[1].rglob("*"):
                    if path.is_file() and "bin" not in path.parts and "__pycache__" not in path.parts and path.suffix != ".pyc":
                        output.write(path, path.relative_to(UPDATER_PATH.parents[2]))
            updater.install_zip(archive, plugin_root=installed)
            script = """import importlib.util, importlib, sys
from pathlib import Path
root = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('installed_plugin_lib', root / 'lib' / '__init__.py')
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
updater = importlib.import_module('installed_plugin_lib.updater')
assert updater.compare_versions('0.1.16-rc.1', '0.1.16') < 0
assert 'packaging' not in sys.modules
assert str(root) in sys.modules[updater.Version.__module__].__file__
assert all((root / 'lib' / '_vendor' / 'packaging' / name).is_file() for name in ('LICENSE', 'LICENSE.BSD', 'LICENSE.APACHE'))
"""
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script, str(installed)],
                cwd=base, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_update_owns_partial_download_until_every_failure_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "universal_spp_plugin"
            root.mkdir()
            (root / "__init__.py").write_text("# original\n", encoding="utf-8")
            archive = Path(tmp) / "update.zip"
            make_zip(archive, {"universal_spp_plugin/__init__.py": "# new\n"})
            info = updater.UpdateInfo("0.1.8", "v0.1.8", "Update", "", archive.name,
                                      "https://example.test/update.zip", sha256=updater.sha256_file(archive))
            for stage in ("download", "verification", "progress", "installation", "interrupt"):
                with self.subTest(stage=stage):
                    info.sha256 = "0" * 64 if stage == "verification" else updater.sha256_file(archive)
                    downloads = []
                    def download(url, path, **kwargs):
                        downloads.append(Path(path))
                        shutil.copyfile(archive, path)
                        if stage == "download":
                            raise OSError("interrupted download")
                        if stage == "interrupt":
                            raise KeyboardInterrupt()
                    def progress(*args):
                        if stage == "progress":
                            raise RuntimeError("closed dialog")
                    with mock.patch.object(updater, "_download_url", side_effect=download), \
                         mock.patch.object(updater, "install_zip", side_effect=OSError("install failed")) as install:
                        with self.assertRaises((OSError, updater.UpdateError, RuntimeError, KeyboardInterrupt)):
                            updater.install_update(info, plugin_root=root, progress=progress)
                    self.assertEqual(install.call_count, int(stage == "installation"))
                    self.assertEqual(len(downloads), 1)
                    self.assertFalse(downloads[0].parent.exists())
                    self.assertEqual((root / "__init__.py").read_text("utf-8"), "# original\n")
                    self.assertEqual(archive.read_bytes()[:2], b"PK")

    def test_successful_update_installs_before_disposing_its_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "universal_spp_plugin"
            root.mkdir()
            (root / "__init__.py").write_text("# old\n", encoding="utf-8")
            archive = Path(tmp) / "update.zip"
            make_zip(archive, {"universal_spp_plugin/__init__.py": "# new\n"})
            info = updater.update_info_from_release({"tag_name": "v0.1.8", "body": "0" * 64,
                "assets": [{"name": "other.zip", "digest": "sha256:" + "0" * 64},
                           {"name": updater.asset_name_for_version("0.1.8"), "browser_download_url": "https://example.test/update.zip",
                            "digest": "sha256:" + updater.sha256_file(archive)}]})
            downloads = []
            def download(url, path, **kwargs):
                downloads.append(Path(path))
                shutil.copyfile(archive, path)
            with mock.patch.object(updater, "_download_url", side_effect=download):
                self.assertTrue(updater.install_update(info, plugin_root=root))
            self.assertEqual((root / "__init__.py").read_text("utf-8"), "# new\n")
            self.assertFalse(downloads[0].parent.exists())

    def test_failed_rollback_preserves_the_reported_recovery_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "universal_spp_plugin"
            root.mkdir()
            (root / "__init__.py").write_text("# old\n", encoding="utf-8")
            archive = Path(tmp) / "update.zip"
            make_zip(archive, {"universal_spp_plugin/__init__.py": "# new\n"})
            calls = []

            def fail_install_and_rollback(source, destination):
                calls.append(source)
                if len(calls) > 1:
                    raise OSError("copy failed")
                return shutil.copytree(source, destination)

            with self.assertRaisesRegex(updater.UpdateError, "Backup is at") as caught:
                updater.install_zip(archive, plugin_root=root, temp_dir=tmp,
                                    copytree_func=fail_install_and_rollback)
            backups = list(Path(tmp).glob("uspp_plugin_backup_*/universal_spp_plugin"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "__init__.py").read_text(encoding="utf-8"), "# old\n")
            self.assertIn(str(backups[0]), str(caught.exception))
            self.assertEqual(list(Path(tmp).glob("uspp_update_install_*")), [])

    def test_install_replaces_plugin_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_root = os.path.join(tmp, "universal_spp_plugin")
            os.makedirs(plugin_root)
            Path(plugin_root, "__init__.py").write_text("# old\n", encoding="utf-8")
            Path(plugin_root, "old_only.txt").write_text("old\n", encoding="utf-8")

            zip_path = os.path.join(tmp, "update.zip")
            make_zip(
                zip_path,
                {
                    "universal_spp_plugin/__init__.py": "# new\n",
                    "universal_spp_plugin/lib/updater.py": "# updater\n",
                },
            )
            updater.install_zip(zip_path, plugin_root=plugin_root, temp_dir=tmp)

            self.assertEqual(Path(plugin_root, "__init__.py").read_text(encoding="utf-8"), "# new\n")
            self.assertFalse(Path(plugin_root, "old_only.txt").exists())
            self.assertTrue(Path(plugin_root, "lib", "updater.py").exists())

    def test_install_rolls_back_on_copy_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_root = os.path.join(tmp, "universal_spp_plugin")
            os.makedirs(plugin_root)
            Path(plugin_root, "__init__.py").write_text("# old\n", encoding="utf-8")

            zip_path = os.path.join(tmp, "update.zip")
            make_zip(zip_path, {"universal_spp_plugin/__init__.py": "# new\n"})

            calls = {"count": 0}

            def fail_second_copy(src, dst, *args, **kwargs):
                calls["count"] += 1
                if calls["count"] == 2:
                    raise RuntimeError("simulated copy failure")
                return shutil.copytree(src, dst, *args, **kwargs)

            with self.assertRaises(updater.UpdateError):
                updater.install_zip(
                    zip_path,
                    plugin_root=plugin_root,
                    temp_dir=tmp,
                    copytree_func=fail_second_copy,
                )

            self.assertEqual(Path(plugin_root, "__init__.py").read_text(encoding="utf-8"), "# old\n")


if __name__ == "__main__":
    unittest.main()
