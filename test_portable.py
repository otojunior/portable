"""Testes do portable.py. Execute com: python3 -m unittest -v"""

import io
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("portable.py")
APP_SCRIPT = b"#!/bin/sh\necho ok\n"


def add_tar_file(tar, name, data=b"", mode=0o644):
    member = tarfile.TarInfo(name)
    member.size, member.mode = len(data), mode
    tar.addfile(member, io.BytesIO(data))


def add_zip_entry(zf, name, data, mode):
    member = zipfile.ZipInfo(name)
    member.create_system = 3
    member.external_attr = mode << 16
    zf.writestr(member, data)


def run_output(path):
    return subprocess.run([path], capture_output=True, text=True, check=True).stdout


class PortableTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # O espaço no HOME exercita as aspas na chave Exec do .desktop.
        self.home = Path(temp.name, "home dir")
        self.work = Path(temp.name, "work")
        self.home.mkdir()
        self.work.mkdir()
        self.portable = self.home / ".local/opt/portable"
        self.bin_dir = self.home / ".local/bin"
        self.apps = self.home / ".local/share/applications"

    def portable_py(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                                env={**os.environ, "HOME": str(self.home)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def write_ini(self, **keys):
        ini = self.work / f"{keys['name']}.ini"
        ini.write_text("[portable]\n" + "".join(f"{key}={value}\n" for key, value in keys.items()))
        return ini

    def make_tar(self, version="1.0"):
        with tarfile.open(self.work / "app.tar.gz", "w:gz") as tar:
            add_tar_file(tar, "./app-1.0/bin/app", APP_SCRIPT, 0o755)
            add_tar_file(tar, "./app-1.0/share/app.png", b"png")
            add_tar_file(tar, "./app-1.0/VERSION", version.encode())

    def test_install_tar_gz_with_rootdir(self):
        self.make_tar()
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app",
                             icon="share/app.png", rootdir="./app-1.0/")
        self.portable_py("install", ini)

        install_dir = self.portable / "myapp"
        self.assertEqual((install_dir / "VERSION").read_text(), "1.0")
        self.assertFalse((install_dir / "app-1.0").exists())
        link = self.bin_dir / "app"
        self.assertEqual(os.readlink(link), str(install_dir / "bin/app"))
        self.assertEqual(run_output(link), "ok\n")
        desktop = (self.apps / "portable-myapp.desktop").read_text()
        self.assertIn(f'Exec="{install_dir}/bin/app"\n', desktop)
        self.assertIn(f"Icon={install_dir}/share/app.png\n", desktop)
        self.assertIn("Categories=Portable;\n", desktop)
        self.assertEqual((self.portable / "portable.installed").read_text(), "myapp\n")
        self.assertEqual(sorted(p.name for p in self.portable.iterdir()), ["myapp", "portable.installed"])

    def test_install_zip_without_rootdir_keeps_permissions_and_symlinks(self):
        archive = self.work / "tool.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            add_zip_entry(zf, "tool.sh", APP_SCRIPT, stat.S_IFREG | 0o755)
            add_zip_entry(zf, "lib/helper.sh", APP_SCRIPT, stat.S_IFREG | 0o755)
            add_zip_entry(zf, "lib/data.txt", b"data", stat.S_IFREG | 0o644)
            add_zip_entry(zf, "current", "tool.sh", stat.S_IFLNK | 0o777)
            add_zip_entry(zf, "escape", "../../outside", stat.S_IFLNK | 0o777)
        ini = self.write_ini(name="tool", url=archive, bin="tool.sh", link="mytool")
        result = self.portable_py("install", ini)

        install_dir = self.portable / "tool"
        self.assertTrue(os.access(install_dir / "lib/helper.sh", os.X_OK))
        self.assertFalse(os.access(install_dir / "lib/data.txt", os.X_OK))
        self.assertEqual(os.readlink(install_dir / "current"), "tool.sh")
        self.assertFalse(os.path.lexists(install_dir / "escape"))
        self.assertIn("escape", result.stderr)
        self.assertEqual(run_output(self.bin_dir / "mytool"), "ok\n")
        self.assertNotIn("Icon=", (self.apps / "portable-tool.desktop").read_text())

    def test_icon_outside_package_is_copied_and_missing_icon_is_optional(self):
        self.make_tar()
        (self.work / "logo.png").write_bytes(b"logo")
        ini = self.write_ini(name="withicon", url="app.tar.gz", bin="bin/app",
                             icon="logo.png", rootdir="app-1.0")
        self.portable_py("install", ini)
        copied = self.portable / "withicon/.portable-icon.png"
        self.assertEqual(copied.read_bytes(), b"logo")
        self.assertIn(f"Icon={copied}\n", (self.apps / "portable-withicon.desktop").read_text())

        ini = self.write_ini(name="noicon", url="app.tar.gz", bin="bin/app", link="app2",
                             icon="missing.png", rootdir="app-1.0")
        self.assertIn("missing.png", self.portable_py("install", ini).stderr)
        self.assertNotIn("Icon=", (self.apps / "portable-noicon.desktop").read_text())

    def test_reinstall_requires_force(self):
        self.make_tar("1.0")
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app", rootdir="app-1.0")
        self.portable_py("install", ini)
        self.make_tar("2.0")
        self.assertIn("já está instalado", self.portable_py("install", ini, ok=False).stderr)

        self.portable_py("install", "--force", ini)
        self.assertEqual((self.portable / "myapp/VERSION").read_text(), "2.0")
        self.assertEqual((self.portable / "portable.installed").read_text(), "myapp\n")

    def test_existing_files_in_bin_dir_are_protected(self):
        self.make_tar()
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app", rootdir="app-1.0")
        self.bin_dir.mkdir(parents=True)
        user_file = self.bin_dir / "app"
        user_file.write_text("script do usuário")
        self.assertIn("não é um link simbólico", self.portable_py("install", "--force", ini, ok=False).stderr)
        self.assertEqual(user_file.read_text(), "script do usuário")
        self.assertFalse(self.portable.exists())

        user_file.unlink()
        user_file.symlink_to(self.work / "app.tar.gz")
        self.assertIn("--force", self.portable_py("install", ini, ok=False).stderr)
        self.portable_py("install", "--force", ini)
        self.assertEqual(os.readlink(user_file), str(self.portable / "myapp/bin/app"))

    def test_wrong_rootdir_fails_without_leftovers(self):
        self.make_tar()
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app", rootdir="wrong")
        self.assertIn("app-1.0", self.portable_py("install", ini, ok=False).stderr)
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app")
        self.assertIn("rootdir=app-1.0", self.portable_py("install", ini, ok=False).stderr)

        self.assertEqual(list(self.portable.iterdir()), [])
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.apps.exists())

    def test_uninstall_removes_everything(self):
        self.make_tar()
        ini = self.write_ini(name="myapp", url="app.tar.gz", bin="bin/app", rootdir="app-1.0")
        self.portable_py("install", ini)
        self.assertIn("myapp", self.portable_py("list").stdout)

        self.portable_py("uninstall", "myapp")
        self.assertFalse((self.portable / "myapp").exists())
        self.assertFalse(os.path.lexists(self.bin_dir / "app"))
        self.assertFalse((self.apps / "portable-myapp.desktop").exists())
        self.assertEqual((self.portable / "portable.installed").read_text(), "")
        self.assertIn("não está instalado", self.portable_py("uninstall", "myapp", ok=False).stderr)


if __name__ == "__main__":
    unittest.main()
