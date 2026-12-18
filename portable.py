#!/usr/bin/env python3
"""Instalador de aplicativos portáteis (.zip / .tar.gz) para Ubuntu, inspirado no Scoop.

Formato do arquivo INI (seção [portable]):

  name     obrigatória  nome do aplicativo (letras, números, ".", "_", "+" e "-")
  url      obrigatória  URL (http, https, ftp ou file) do .zip/.tar.gz, ou caminho
                        local (relativo ao arquivo INI)
  bin      obrigatória  executável, relativo ao diretório de instalação
  link     opcional     nome do link simbólico em ~/.local/bin (padrão: nome do bin)
  icon     opcional     ícone, relativo ao diretório de instalação; se não estiver
                        no pacote, é procurado relativo ao arquivo INI (aceita também
                        caminho absoluto ou URL) e copiado para a instalação
  rootdir  opcional     diretório raiz dentro do pacote; seu conteúdo é instalado
                        diretamente em ~/.local/opt/portable/<name>

Arquivos gerados:

  ~/.local/opt/portable/<name>/                          aplicativo
  ~/.local/opt/portable/portable.installed               registro (um nome por linha)
  ~/.local/bin/<link>                                    link para o executável
  ~/.local/share/applications/portable-<name>.desktop    atalho (categoria Portable)
"""

from __future__ import annotations

import argparse
import configparser
import http.client
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

HOME = Path.home()
PORTABLE_DIR = HOME / ".local" / "opt" / "portable"
REGISTRY_FILE = PORTABLE_DIR / "portable.installed"
BIN_DIR = HOME / ".local" / "bin"
APPLICATIONS_DIR = HOME / ".local" / "share" / "applications"

INI_SECTION = "portable"
INI_KEYS = ("name", "url", "bin", "link", "icon", "rootdir")
REQUIRED_KEYS = ("name", "url", "bin")
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")

DESKTOP_CATEGORY = "Portable"
ICON_COPY_NAME = ".portable-icon"
IMAGE_SUFFIXES = {".png", ".svg", ".xpm", ".ico", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
# Caracteres que obrigam o uso de aspas na chave Exec (Desktop Entry Specification).
EXEC_RESERVED = re.compile(r"""[\s"'\\<>~|&;$*?#()`]""")

REMOTE_SCHEMES = {"http", "https", "ftp"}
USER_AGENT = "portable.py/1.0"
CHUNK_SIZE = 1 << 20


class PortableError(Exception):
    """Erro esperado: exibido ao usuário sem traceback."""


def info(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    clear_line = "\r\033[K" if sys.stderr.isatty() else ""
    print(f"{clear_line}aviso: {message}", file=sys.stderr, flush=True)


class StatusLine:
    """Linha de progresso transitória no terminal (só quando stderr é um TTY)."""

    def __init__(self) -> None:
        self.enabled = sys.stderr.isatty()

    def __enter__(self) -> StatusLine:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.update("")

    def update(self, text: str) -> None:
        if self.enabled:
            sys.stderr.write(f"\r\033[K  {text}" if text else "\r\033[K")
            sys.stderr.flush()


@dataclass(frozen=True)
class AppSpec:
    name: str
    url: str
    bin: str
    link: str
    icon: str | None
    rootdir: str | None
    ini_dir: Path

    @property
    def install_dir(self) -> Path:
        return app_dir(self.name)

    @property
    def link_path(self) -> Path:
        return BIN_DIR / self.link

    @property
    def desktop_path(self) -> Path:
        return desktop_file(self.name)


def app_dir(name: str) -> Path:
    return PORTABLE_DIR / name


def desktop_file(name: str) -> Path:
    return APPLICATIONS_DIR / f"portable-{name}.desktop"


# --- Arquivo INI --------------------------------------------------------------

def load_spec(ini_path: Path) -> AppSpec:
    # Sem interpolação: URLs costumam conter "%" (ex.: %20).
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(ini_path, encoding="utf-8-sig") as ini_file:
            parser.read_file(ini_file)
    except OSError as e:
        raise PortableError(f"não foi possível ler {ini_path}: {e.strerror or e}") from None
    except (configparser.Error, UnicodeDecodeError) as e:
        raise PortableError(f"arquivo INI inválido ({ini_path}): {e}") from None
    if not parser.has_section(INI_SECTION):
        raise PortableError(f"seção [{INI_SECTION}] não encontrada em {ini_path}")

    section = parser[INI_SECTION]
    unknown = sorted(set(section) - set(INI_KEYS))
    if unknown:
        warn(f"chaves desconhecidas ignoradas em [{INI_SECTION}]: {', '.join(unknown)}")
    values = {key: section.get(key, "").strip() for key in INI_KEYS}
    missing = [key for key in REQUIRED_KEYS if not values[key]]
    if missing:
        raise PortableError(f"chaves obrigatórias ausentes em [{INI_SECTION}]: {', '.join(missing)}")

    name = values["name"]
    if not NAME_PATTERN.fullmatch(name):
        raise PortableError(f"name inválido: {name!r} (use letras, números, '.', '_', '+' e '-')")
    bin_path = package_path(values["bin"], "bin")
    link = values["link"] or PurePosixPath(bin_path).name
    if "/" in link or link in (".", ".."):
        raise PortableError(f"link inválido: {link!r} (informe apenas o nome do link)")
    rootdir = package_path(values["rootdir"], "rootdir") if values["rootdir"] else None
    return AppSpec(name=name, url=values["url"], bin=bin_path, link=link,
                   icon=values["icon"] or None, rootdir=rootdir,
                   ini_dir=ini_path.resolve().parent)


def package_path(value: str, key: str) -> str:
    """Normaliza um caminho relativo ao pacote (ex.: "./sts-5.5.0.RELEASE/" -> "sts-5.5.0.RELEASE")."""
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise PortableError(f"{key} deve ser um caminho relativo dentro do pacote: {value!r}")
    return str(path)


# --- Registro de aplicativos instalados ---------------------------------------

def read_registry() -> list[str]:
    try:
        lines = REGISTRY_FILE.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return sorted({line.strip() for line in lines if line.strip()})


def write_registry(names: set[str]) -> None:
    PORTABLE_DIR.mkdir(parents=True, exist_ok=True)
    temp = REGISTRY_FILE.with_name(REGISTRY_FILE.name + ".tmp")
    temp.write_text("".join(f"{name}\n" for name in sorted(names)), encoding="utf-8")
    os.replace(temp, REGISTRY_FILE)


# --- Download -----------------------------------------------------------------

def is_remote(location: str) -> bool:
    return urllib.parse.urlsplit(location).scheme.lower() in REMOTE_SCHEMES


def local_path(location: str, base_dir: Path) -> Path:
    parts = urllib.parse.urlsplit(location)
    if parts.scheme.lower() == "file":
        location = urllib.request.url2pathname(parts.path)
    return base_dir / Path(location).expanduser()


def download(url: str, dest: Path, *, show_progress: bool = True) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            total = int(response.headers.get("Content-Length") or 0)
            received = 0
            with open(dest, "wb") as output, StatusLine() as status:
                while chunk := response.read(CHUNK_SIZE):
                    output.write(chunk)
                    received += len(chunk)
                    if show_progress:
                        status.update(progress_text(received, total))
    except urllib.error.HTTPError as e:
        raise PortableError(f"falha ao baixar {url}: HTTP {e.code} {e.reason}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise PortableError(f"falha ao baixar {url}: {getattr(e, 'reason', e)}") from None
    if total and received != total:
        raise PortableError(f"download incompleto de {url}: {received} de {total} bytes")


def progress_text(received: int, total: int) -> str:
    if total:
        return f"{format_size(received)} de {format_size(total)} ({received * 100 // total}%)"
    return format_size(received)


def format_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def fetch_package(spec: AppSpec, workdir: Path) -> Path:
    if is_remote(spec.url):
        info(f"Baixando {spec.url}")
        archive = workdir / "download"
        download(spec.url, archive)
        return archive
    archive = local_path(spec.url, spec.ini_dir)
    if not archive.is_file():
        raise PortableError(f"pacote não encontrado: {archive}")
    return archive


# --- Extração -----------------------------------------------------------------

def extract_archive(archive: Path, dest: Path) -> None:
    try:
        if zipfile.is_zipfile(archive):
            extract_zip(archive, dest)
        elif tarfile.is_tarfile(archive):
            extract_tar(archive, dest)
        else:
            raise PortableError("formato de pacote não suportado (use .zip ou .tar.gz)")
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError) as e:
        raise PortableError(f"falha ao extrair o pacote: {e}") from None


def extract_tar(archive: Path, dest: Path) -> None:
    data_filter = getattr(tarfile, "data_filter", None)
    if data_filter is None:
        raise PortableError("este Python não suporta extração segura de .tar.gz (use Python >= 3.10.12)")

    with tarfile.open(archive) as tar, StatusLine() as status:
        count = 0

        def safe_filter(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
            nonlocal count
            count += 1
            if count % 500 == 0:
                status.update(f"{count} itens extraídos")
            try:
                return data_filter(member, path)
            except tarfile.FilterError as e:
                # Arquivos que escapariam do destino abortam a instalação;
                # links para fora do pacote e arquivos especiais são ignorados.
                if member.isfile() or member.isdir():
                    raise
                warn(f"ignorando '{member.name}' do pacote: {e}")
                return None

        tar.extractall(dest, filter=safe_filter)


def extract_zip(archive: Path, dest: Path) -> None:
    root = os.path.realpath(dest)
    symlinks = []
    with zipfile.ZipFile(archive) as zf, StatusLine() as status:
        for count, member in enumerate(zf.infolist(), 1):
            # O zipfile não restaura permissões Unix nem links simbólicos sozinho.
            mode = member.external_attr >> 16 if member.create_system == 3 else 0
            if stat.S_ISLNK(mode):
                symlinks.append(member)
                continue
            extracted = zf.extract(member, root)
            if mode & 0o777 and not member.is_dir():
                os.chmod(extracted, (mode & 0o755) | 0o600)
            if count % 500 == 0:
                status.update(f"{count} itens extraídos")
        # Links são criados por último para que nenhum arquivo seja gravado através deles.
        for member in symlinks:
            create_zip_symlink(zf, member, root)


def create_zip_symlink(zf: zipfile.ZipFile, member: zipfile.ZipInfo, root: str) -> None:
    name = "/".join(part for part in member.filename.split("/") if part not in ("", ".", ".."))
    target = zf.read(member).decode("utf-8", "surrogateescape")
    parent = os.path.realpath(os.path.dirname(os.path.join(root, name)))
    if (not name or os.path.isabs(target) or not is_within(parent, root)
            or not is_within(os.path.realpath(os.path.join(parent, target)), root)):
        warn(f"ignorando o link '{member.filename}' do pacote: aponta para fora do pacote ({target})")
        return
    link = os.path.join(parent, os.path.basename(name))
    if not os.path.lexists(link):
        os.makedirs(parent, exist_ok=True)
        os.symlink(target, link)


def is_within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    path, root = os.fspath(path), os.fspath(root).rstrip(os.sep)
    return path == root or path.startswith(root + os.sep)


# --- Conteúdo do pacote -------------------------------------------------------

def package_root(extracted: Path, spec: AppSpec) -> Path:
    entries = sorted(entry.name for entry in extracted.iterdir())
    if not entries:
        raise PortableError("o pacote está vazio")
    if spec.rootdir is None:
        return extracted
    root = extracted / spec.rootdir
    if root.is_symlink() or not root.is_dir():
        raise PortableError(f"rootdir '{spec.rootdir}' não encontrado no pacote "
                            f"(conteúdo da raiz do pacote: {summarize(entries)})")
    ignored = [entry for entry in entries if entry != PurePosixPath(spec.rootdir).parts[0]]
    if ignored:
        warn(f"itens fora de '{spec.rootdir}' não serão instalados: {summarize(ignored)}")
    return root


def summarize(names: list[str], limit: int = 10) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" e mais {len(names) - limit}" if len(names) > limit else "")


def check_executable(root: Path, extracted: Path, spec: AppSpec) -> None:
    executable = root / spec.bin
    if not executable.is_file():
        hint = ""
        top = list(extracted.iterdir())
        if spec.rootdir is None and len(top) == 1 and (top[0] / spec.bin).is_file():
            hint = f" (o pacote tem o diretório raiz '{top[0].name}': faltou rootdir={top[0].name}?)"
        raise PortableError(f"executável '{spec.bin}' não encontrado no pacote{hint}")
    mode = executable.stat().st_mode
    if not mode & stat.S_IXUSR:
        # Pacotes .zip gerados no Windows não guardam o bit de execução.
        executable.chmod(mode | ((mode & 0o444) >> 2))


def prepare_icon(spec: AppSpec, root: Path) -> str | None:
    """Localiza o ícone e devolve seu caminho relativo à instalação (None se não houver)."""
    if not spec.icon:
        return None
    if is_remote(spec.icon):
        suffix = PurePosixPath(urllib.parse.urlsplit(spec.icon).path).suffix.lower()
        copy_name = ICON_COPY_NAME + (suffix if suffix in IMAGE_SUFFIXES else ".png")
        try:
            download(spec.icon, root / copy_name, show_progress=False)
        except PortableError as e:
            (root / copy_name).unlink(missing_ok=True)
            warn(f"{e}; o atalho ficará sem ícone")
            return None
        return copy_name
    inside = PurePosixPath(spec.icon)
    if not inside.is_absolute() and ".." not in inside.parts and (root / inside).is_file():
        return str(inside)
    source = local_path(spec.icon, spec.ini_dir)
    if not source.is_file():
        warn(f"ícone '{spec.icon}' não encontrado no pacote nem em {source}; o atalho ficará sem ícone")
        return None
    copy_name = ICON_COPY_NAME + source.suffix.lower()
    shutil.copyfile(source, root / copy_name)
    return copy_name


# --- Atalho .desktop ----------------------------------------------------------

def desktop_entry(name: str, executable: Path, icon: Path | None) -> str:
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={desktop_string(name)}",
        f"Exec={desktop_exec(str(executable))}",
        f"TryExec={desktop_string(str(executable))}",
    ]
    if icon is not None:
        lines.append(f"Icon={desktop_string(str(icon))}")
    lines += ["Terminal=false", f"Categories={DESKTOP_CATEGORY};"]
    return "\n".join(lines) + "\n"


def desktop_string(value: str) -> str:
    return (value.replace("\\", "\\\\").replace("\n", "\\n")
            .replace("\t", "\\t").replace("\r", "\\r"))


def desktop_exec(path: str) -> str:
    if EXEC_RESERVED.search(path):
        path = '"' + re.sub(r'(["`$\\])', r"\\\1", path) + '"'
    return desktop_string(path.replace("%", "%%"))


# --- Links simbólicos ---------------------------------------------------------

def link_target(link: Path) -> str:
    return os.path.normpath(os.path.join(link.parent, os.readlink(link)))


def links_into(directory: Path) -> list[Path]:
    """Links simbólicos de ~/.local/bin que apontam para dentro de `directory`."""
    if not BIN_DIR.is_dir():
        return []
    roots = {os.path.normpath(directory), os.path.realpath(directory)}
    return sorted(entry for entry in BIN_DIR.iterdir()
                  if entry.is_symlink() and any(is_within(link_target(entry), root) for root in roots))


def check_link_available(spec: AppSpec, force: bool) -> None:
    link = spec.link_path
    if not os.path.lexists(link):
        return
    if not link.is_symlink():
        raise PortableError(f"{link} já existe e não é um link simbólico; "
                            "remova-o ou escolha outro nome com 'link='")
    target = link_target(link)
    # Links quebrados ou que já apontam para esta instalação podem ser substituídos.
    replaceable = force or not link.exists() or is_within(target, os.path.normpath(spec.install_dir))
    if not replaceable:
        raise PortableError(f"o link {link} já existe e aponta para {target} (use --force para substituí-lo)")


def create_link(link: Path, target: Path) -> None:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(link):
        if not link.is_symlink():
            raise PortableError(f"{link} já existe e não é um link simbólico")
        link.unlink()
    link.symlink_to(target)


# --- Diretórios ---------------------------------------------------------------

def replace_dir(source: Path, target: Path, backup: Path) -> None:
    """Move `source` para `target`, guardando a instalação anterior em `backup`."""
    if os.path.lexists(target):
        os.rename(target, backup)
    try:
        os.rename(source, target)
    except BaseException:
        if os.path.lexists(backup):
            os.rename(backup, target)
        raise


def remove_tree(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except PermissionError:
        # Diretórios sem permissão de escrita (criados pelo aplicativo) impedem a remoção.
        for dirpath, dirnames, _ in os.walk(path):
            for directory in (dirpath, *(os.path.join(dirpath, name) for name in dirnames)):
                if not os.path.islink(directory):
                    os.chmod(directory, os.lstat(directory).st_mode | stat.S_IRWXU)
        shutil.rmtree(path)


# --- Comandos -----------------------------------------------------------------

def install(ini_path: Path, force: bool = False) -> None:
    info(f"==> Instalando {ini_path}")
    spec = load_spec(ini_path)
    registered = spec.name in read_registry()
    if registered and not force:
        raise PortableError(f"'{spec.name}' já está instalado (use --force para reinstalar)")
    if os.path.lexists(spec.install_dir) and not registered and not force:
        raise PortableError(f"{spec.install_dir} já existe (use --force para substituí-lo)")
    check_link_available(spec, force)

    PORTABLE_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{spec.name}.", suffix=".tmp", dir=PORTABLE_DIR))
    try:
        archive = fetch_package(spec, staging)
        info(f"Extraindo {PurePosixPath(urllib.parse.urlsplit(spec.url).path).name}")
        extracted = staging / "extract"
        extracted.mkdir()
        extract_archive(archive, extracted)
        if archive.parent == staging:
            archive.unlink()
        root = package_root(extracted, spec)
        check_executable(root, extracted, spec)
        icon = prepare_icon(spec, root)
        replace_dir(root, spec.install_dir, staging / "previous")
    finally:
        remove_tree(staging)

    # Registra antes de criar link e atalho: se algo falhar daqui em diante,
    # "install --force" ou "uninstall" resolvem.
    write_registry({*read_registry(), spec.name})
    executable = spec.install_dir / spec.bin
    create_link(spec.link_path, executable)
    for stale in links_into(spec.install_dir):
        if not stale.exists():  # links quebrados deixados por uma versão anterior
            stale.unlink()
    APPLICATIONS_DIR.mkdir(parents=True, exist_ok=True)
    icon_path = spec.install_dir / icon if icon else None
    spec.desktop_path.write_text(desktop_entry(spec.name, executable, icon_path), encoding="utf-8")

    info(f"Diretório: {spec.install_dir}")
    info(f"Link:      {spec.link_path} -> {executable}")
    info(f"Atalho:    {spec.desktop_path}")
    info(f"'{spec.name}' instalado com sucesso.")


def uninstall(name: str) -> None:
    if name not in read_registry():
        raise PortableError(f"'{name}' não está instalado")
    if not NAME_PATTERN.fullmatch(name):
        raise PortableError(f"nome inválido no registro: {name!r}")
    info(f"==> Desinstalando {name}")
    install_dir = app_dir(name)
    for link in links_into(install_dir):
        link.unlink()
        info(f"Link removido:      {link}")
    desktop = desktop_file(name)
    if os.path.lexists(desktop):
        desktop.unlink()
        info(f"Atalho removido:    {desktop}")
    if os.path.lexists(install_dir):
        if install_dir.is_dir() and not install_dir.is_symlink():
            remove_tree(install_dir)
        else:
            install_dir.unlink()
        info(f"Diretório removido: {install_dir}")
    write_registry(set(read_registry()) - {name})
    info(f"'{name}' desinstalado.")


def list_installed() -> None:
    names = read_registry()
    if not names:
        info("Nenhum aplicativo instalado.")
        return
    width = max(len(name) for name in names)
    for name in names:
        links = ", ".join(link.name for link in links_into(app_dir(name))) or "-"
        missing = "" if app_dir(name).is_dir() else "  (diretório ausente)"
        info(f"{name:<{width}}  {links}{missing}")


def warn_if_bin_dir_not_in_path() -> None:
    path_dirs = {os.path.normpath(os.path.expanduser(entry))
                 for entry in os.environ.get("PATH", "").split(os.pathsep) if entry}
    if os.path.normpath(BIN_DIR) not in path_dirs:
        warn(f"{BIN_DIR} não está no PATH (no Ubuntu ele é incluído no próximo login)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portable.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")
    install_cmd = commands.add_parser("install", help="instala aplicativos a partir de arquivos INI")
    install_cmd.add_argument("ini", nargs="+", type=Path, help="arquivo INI com a seção [portable]")
    install_cmd.add_argument("-f", "--force", action="store_true",
                             help="reinstala e substitui diretório e link existentes")
    uninstall_cmd = commands.add_parser("uninstall", aliases=["remove"], help="desinstala aplicativos")
    uninstall_cmd.add_argument("names", nargs="+", metavar="nome", help="nome do aplicativo (chave name)")
    commands.add_parser("list", help="lista os aplicativos instalados")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        list_installed()
        return 0
    if args.command == "install":
        items, action = args.ini, lambda ini: install(ini, args.force)
    else:
        items, action = args.names, uninstall

    status = 0
    try:
        for item in items:
            try:
                action(item)
            except (PortableError, OSError) as e:
                print(f"erro: {e}", file=sys.stderr)
                status = 1
    except KeyboardInterrupt:
        print("\ninterrompido.", file=sys.stderr)
        return 130
    if args.command == "install" and status == 0:
        warn_if_bin_dir_not_in_path()
    return status


if __name__ == "__main__":
    sys.exit(main())
