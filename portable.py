# Portable.py - Gerenciador de aplicativos portáteis
# Descrição: Gerencia a instalação e execução de aplicativos portáteis no sistema.
# Autor: Oto Soares Coelho Junior
# Versão: 1.0

#!/usr/bin/env python3

import argparse
import configparser
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

from pathlib import Path, PurePosixPath
from urllib.parse import urlparse


# ============================================================
# Diretórios
# ============================================================

HOME = Path.home()

OPT_DIR = HOME / ".local/opt/portable"
BIN_DIR = HOME / ".local/bin/portable"
APP_DIR = HOME / ".local/share/applications"
REGISTRY = OPT_DIR / "portable.installed"
METADATA_DIR = OPT_DIR / ".metadata"


# ============================================================
# Utilitários
# ============================================================

def initialize():
    OPT_DIR.mkdir(parents=True, exist_ok=True)
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    APP_DIR.mkdir(parents=True, exist_ok=True)
    METADATA_DIR.mkdir(parents=True, exist_ok=True)

    if not REGISTRY.exists():
        REGISTRY.touch()


def validate_name(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value):
        raise ValueError(f"Nome inválido: {value}")

    return value


def safe_relative_path(value):
    path = PurePosixPath(value)

    if (
        not value
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in value
        or (path.parts and path.parts[0].endswith(":"))
    ):
        raise ValueError(f"Caminho relativo inválido: {value}")

    return path


def registry_entries():
    if not REGISTRY.exists():
        return []

    return [
        line.strip()
        for line in REGISTRY.read_text().splitlines()
        if line.strip()
    ]


def update_registry(entries):
    temporary = REGISTRY.with_suffix(".tmp")

    temporary.write_text(
        "".join(f"{name}\n" for name in sorted(set(entries)))
    )

    temporary.replace(REGISTRY)


def metadata_file(name):
    return METADATA_DIR / f"{name}.json"


def save_metadata(name, data):
    path = metadata_file(name)
    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(data, indent=4, ensure_ascii=False)
    )

    temporary.replace(path)


def load_metadata(name):
    path = metadata_file(name)

    if not path.is_file():
        raise RuntimeError(f"Metadados não encontrados: {name}")

    return json.loads(path.read_text())


def download(url, destination):
    print(f"Downloading: {url}")

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "portable.py/1.0"}
    )

    with urllib.request.urlopen(request, timeout=60) as response:
        with destination.open("wb") as output:
            shutil.copyfileobj(response, output)

    print(f"Download concluído: {destination.stat().st_size} bytes")


# ============================================================
# Extração segura de ZIP
# ============================================================

def extract_zip(archive, destination):
    print("Extraindo ZIP...")

    base = destination.resolve()

    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            name = member.filename.replace("\\", "/")
            relative = safe_relative_path(name)

            if not relative.parts:
                continue

            target = destination.joinpath(*relative.parts)
            resolved = target.resolve()

            if not resolved.is_relative_to(base):
                raise ValueError(f"Caminho inseguro no ZIP: {name}")

            mode = member.external_attr >> 16

            if stat.S_ISLNK(mode):
                raise ValueError(
                    f"Links simbólicos em ZIP não são suportados: {name}"
                )

            if not (member.is_dir() or stat.S_ISREG(mode) or mode == 0):
                raise ValueError(
                    f"Tipo de arquivo não suportado no ZIP: {name}"
                )

            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)

            with zf.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)

            permissions = mode & 0o777

            if permissions:
                target.chmod(permissions)


# ============================================================
# Extração de TAR.GZ
# ============================================================

def extract_tar(archive, destination):
    print("Extraindo TAR.GZ...")

    if sys.version_info < (3, 12):
        raise RuntimeError(
            "A extração segura de TAR requer Python 3.12 ou superior."
        )

    with tarfile.open(archive, "r:gz") as tf:
        tf.extractall(destination, filter="data")


# ============================================================
# Preparação da estrutura de instalação
# ============================================================

def prepare_payload(unpack_dir, payload_dir, rootdir):
    if rootdir:
        root = safe_relative_path(rootdir)
        source = unpack_dir.joinpath(*root.parts)

        if not source.is_dir() or source.is_symlink():
            raise RuntimeError(
                f"Diretório rootdir não encontrado no pacote: {rootdir}"
            )

        print(f"Removendo diretório raiz interno: {rootdir}")

    else:
        source = unpack_dir

    payload_dir.mkdir(parents=True)

    for item in source.iterdir():
        shutil.move(str(item), str(payload_dir / item.name))


# ============================================================
# Arquivo .desktop
# ============================================================

def desktop_quote(value):
    value = str(value)

    for character in ("\\", '"', "`", "$"):
        value = value.replace(character, "\\" + character)

    return f'"{value}"'


def create_desktop(name, config, install_dir, link_path):
    desktop_file = APP_DIR / f"{name}.desktop"

    display_name = config.get("display_name", name)
    comment = config.get("comment", "Portable application")

    icon = config.get("icon", fallback="").strip()

    lines = [
        "[Desktop Entry]",
        "Version=1.0",
        "Type=Application",
        f"Name={display_name}",
        f"Comment={comment}",
        f"Exec={desktop_quote(link_path)}",
        "Terminal=false",
        "Categories=Utility;X-Portable;",
        "X-Portable=true",
    ]

    if icon:
        icon_path = install_dir / safe_relative_path(icon)

        if icon_path.is_file():
            lines.append(f"Icon={desktop_quote(icon_path)}")
        else:
            print(f"Warning: ícone não encontrado: {icon_path}")

    desktop_file.write_text("\n".join(lines) + "\n")
    desktop_file.chmod(0o644)

    return desktop_file


# ============================================================
# Instalação
# ============================================================

def install(ini_file):
    initialize()

    parser = configparser.ConfigParser(interpolation=None)

    if not parser.read(ini_file):
        raise RuntimeError(f"Não foi possível ler: {ini_file}")

    if not parser.has_section("portable"):
        raise RuntimeError("Seção [portable] não encontrada.")

    config = parser["portable"]

    name = validate_name(config.get("name", "").strip())
    url = config.get("url", "").strip()
    binary = config.get("bin", "").strip()

    if not url or not binary:
        raise ValueError("Os parâmetros url e bin são obrigatórios.")

    parsed_url = urlparse(url)
    extension = parsed_url.path.lower()

    if extension.endswith(".zip"):
        archive_type = "zip"
    elif extension.endswith(".tar.gz") or extension.endswith(".tgz"):
        archive_type = "tar"
    else:
        raise ValueError("Formato não suportado. Utilize ZIP ou TAR.GZ.")

    binary_relative = safe_relative_path(binary)

    link = config.get("link", fallback="").strip() or binary_relative.name
    validate_name(link)

    rootdir = config.get("rootdir", fallback="").strip()

    if rootdir:
        safe_relative_path(rootdir)

    target = OPT_DIR / name
    link_path = BIN_DIR / link
    desktop_file = APP_DIR / f"{name}.desktop"

    if name in registry_entries() or target.exists() or target.is_symlink():
        raise RuntimeError(
            f"{name} já está instalado. Desinstale antes de reinstalar."
        )

    if link_path.exists() or link_path.is_symlink():
        raise RuntimeError(f"O link já existe: {link_path}")

    if desktop_file.exists():
        raise RuntimeError(f"O atalho já existe: {desktop_file}")

    print(f"\nInstalando: {name}")

    temporary = Path(
        tempfile.mkdtemp(prefix=f".{name}.", dir=OPT_DIR)
    )

    archive = temporary / f"package.{archive_type}"
    unpack_dir = temporary / "unpacked"
    payload_dir = temporary / "payload"

    unpack_dir.mkdir()

    installed = False
    link_created = False
    desktop_created = False

    try:
        download(url, archive)

        if archive_type == "zip":
            extract_zip(archive, unpack_dir)
        else:
            extract_tar(archive, unpack_dir)

        prepare_payload(unpack_dir, payload_dir, rootdir)

        binary_path = payload_dir.joinpath(*binary_relative.parts)

        if not binary_path.is_file() or binary_path.is_symlink():
            raise RuntimeError(
                f"Executável não encontrado: {binary}"
            )

        # Garante permissão de execução para o usuário.
        binary_path.chmod(
            binary_path.stat().st_mode | stat.S_IXUSR
        )

        # Move o conteúdo preparado para o destino definitivo.
        payload_dir.rename(target)
        installed = True

        # Cria o link simbólico.
        binary_path = target.joinpath(*binary_relative.parts)
        link_path.symlink_to(binary_path)
        link_created = True

        # Gera o atalho.
        create_desktop(name, config, target, link_path)
        desktop_created = True

        # Salva os metadados.
        save_metadata(name, {
            "name": name,
            "url": url,
            "bin": binary,
            "link": link,
            "icon": config.get("icon", fallback=""),
            "rootdir": rootdir,
            "install_dir": str(target),
            "link_path": str(link_path),
            "desktop_file": str(desktop_file),
        })

        # Atualiza o registro.
        update_registry(registry_entries() + [name])

        print(f"\nInstalação concluída: {name}")
        print(f"Diretório: {target}")
        print(f"Executável: {link_path}")
        print(f"Atalho: {desktop_file}")

    except Exception:
        if desktop_created:
            desktop_file.unlink(missing_ok=True)

        if link_created:
            link_path.unlink(missing_ok=True)

        if installed:
            shutil.rmtree(target, ignore_errors=True)

        raise

    finally:
        shutil.rmtree(temporary, ignore_errors=True)


# ============================================================
# Desinstalação
# ============================================================

def uninstall(name):
    initialize()
    name = validate_name(name)

    if name not in registry_entries():
        raise RuntimeError(f"Aplicação não instalada: {name}")

    metadata = load_metadata(name)

    target = OPT_DIR / name
    link_path = BIN_DIR / metadata["link"]
    desktop_file = APP_DIR / f"{name}.desktop"

    print(f"Desinstalando: {name}")

    # Remove somente o link simbólico que aponta para a instalação.
    if link_path.is_symlink():
        expected_target = target.resolve()

        if link_path.resolve() == expected_target:
            link_path.unlink()
        else:
            print(f"Warning: link alterado, preservando: {link_path}")

    elif link_path.exists():
        print(f"Warning: arquivo não é link simbólico: {link_path}")

    # Remove o atalho somente se for gerenciado pelo portable.py.
    if desktop_file.is_file():
        content = desktop_file.read_text(errors="replace")

        if "X-Portable=true" in content:
            desktop_file.unlink()
        else:
            print(f"Warning: atalho alterado, preservando: {desktop_file}")

    # Remove a instalação.
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)

    # Remove os metadados e atualiza o registro.
    metadata_file(name).unlink(missing_ok=True)

    update_registry([
        entry for entry in registry_entries()
        if entry != name
    ])

    print(f"Aplicação removida: {name}")


# ============================================================
# Listagem
# ============================================================

def list_installed():
    initialize()

    entries = registry_entries()

    if not entries:
        print("Nenhuma aplicação instalada.")
        return

    print(f"{'APPLICATION':<35} {'STATUS'}")
    print("-" * 50)

    for name in entries:
        status = "OK" if (OPT_DIR / name).is_dir() else "MISSING"
        print(f"{name:<35} {status}")


# ============================================================
# Informações
# ============================================================

def info(name):
    name = validate_name(name)

    if name not in registry_entries():
        raise RuntimeError(f"Aplicação não instalada: {name}")

    metadata = load_metadata(name)

    print(json.dumps(
        metadata,
        indent=4,
        ensure_ascii=False
    ))


# ============================================================
# CLI
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        prog="portable.py",
        description="Portable application manager for Linux."
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True
    )

    install_parser = subparsers.add_parser(
        "install",
        help="Install an application."
    )
    install_parser.add_argument("ini")

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="Uninstall an application."
    )
    uninstall_parser.add_argument("name")

    subparsers.add_parser(
        "list",
        help="List installed applications."
    )

    info_parser = subparsers.add_parser(
        "info",
        help="Show application information."
    )
    info_parser.add_argument("name")

    args = parser.parse_args()

    try:
        if args.command == "install":
            install(Path(args.ini).expanduser())

        elif args.command == "uninstall":
            uninstall(args.name)

        elif args.command == "list":
            list_installed()

        elif args.command == "info":
            info(args.name)

    except (ValueError, RuntimeError, OSError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
