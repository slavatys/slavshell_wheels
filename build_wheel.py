#!/usr/bin/env python3
"""Build a PyO3/maturin-style Android wheel for Chaquopy.

Supported scope:
- PyPI source distributions (.tar.gz)
- One PyO3 extension module declared by maturin's module-name
- Android NDK Linux x86_64 host toolchain
- armeabi-v7a and arm64-v8a Android targets

This is not a general replacement for maturin. Review package-specific Cargo
features and native dependencies before using it for another project.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile

try:
    import tomllib
except ImportError:
    print("ERROR: Python 3.11+ is required.", file=sys.stderr)
    raise SystemExit(2)


ABIS = {
    "armeabi-v7a": {
        "rust_target": "armv7-linux-androideabi",
        "clang": "armv7a-linux-androideabi21-clang",
        "clangxx": "armv7a-linux-androideabi21-clang++",
        "wheel_tag": "android_21_armeabi_v7a",
        "elf_machine": "ARM",
        "pointer_width": 32,
    },
    "arm64-v8a": {
        "rust_target": "aarch64-linux-android",
        "clang": "aarch64-linux-android21-clang",
        "clangxx": "aarch64-linux-android21-clang++",
        "wheel_tag": "android_21_arm64_v8a",
        "elf_machine": "AArch64",
        "pointer_width": 64,
    },
}
USER_AGENT = "slavshell-android-wheel-builder/2.1"
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024


def fetch(url: str, limit: int = MAX_DOWNLOAD_BYTES) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=180) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise RuntimeError(f"Download too large: {url}")
    return payload


def run(command: list[str], *, cwd: Path, env: dict[str, str]) -> None:
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)


def safe_extract_tar(payload: bytes, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()

    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            relative = PurePosixPath(member.name)
            if relative.is_absolute() or ".." in relative.parts:
                raise RuntimeError(f"Unsafe path in sdist: {member.name}")
            resolved = (destination / Path(*relative.parts)).resolve()
            if resolved != root and root not in resolved.parents:
                raise RuntimeError(f"Archive path escapes extraction directory: {member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise RuntimeError(f"Links and device files are not allowed: {member.name}")

        try:
            archive.extractall(destination, members=members, filter="data")
        except TypeError:
            # Python 3.11 has no filter argument; member paths and link types
            # have already been checked above.
            archive.extractall(destination, members=members)

    pyprojects = [p for p in destination.rglob("pyproject.toml") if p.is_file()]
    if len(pyprojects) != 1:
        raise RuntimeError(
            f"Expected exactly one pyproject.toml in sdist; found {len(pyprojects)}"
        )
    return pyprojects[0].parent


def fetch_sdist(package: str, version: str, work: Path) -> Path:
    metadata = json.loads(fetch(f"https://pypi.org/pypi/{package}/{version}/json"))
    sdists = [item for item in metadata.get("urls", [])
              if item.get("packagetype") == "sdist"]
    if len(sdists) != 1:
        raise RuntimeError(
            f"Expected exactly one sdist for {package}=={version}; found {len(sdists)}"
        )

    sdist = sdists[0]
    payload = fetch(sdist["url"])
    expected = sdist.get("digests", {}).get("sha256")
    actual = hashlib.sha256(payload).hexdigest()
    if not expected or actual != expected:
        raise RuntimeError(f"SHA256 verification failed for {sdist.get('filename', package)}")

    return safe_extract_tar(payload, work / "source")


def parse_plan(source: Path) -> dict:
    pyproject = tomllib.loads((source / "pyproject.toml").read_text("utf-8"))
    maturin = pyproject.get("tool", {}).get("maturin", {})
    manifest = (source / maturin.get("manifest-path", "Cargo.toml")).resolve()
    if not manifest.is_file():
        raise RuntimeError(f"Cargo manifest does not exist: {manifest}")

    cargo = tomllib.loads(manifest.read_text("utf-8"))
    lib = cargo.get("lib", {})
    if not lib.get("name"):
        raise RuntimeError("Cargo.toml must define [lib].name")

    cargo_features = cargo.get("features", {})
    if not isinstance(cargo_features, dict):
        raise RuntimeError("Cargo [features] must be a table")

    # Keep Cargo defaults unless maturin explicitly disables them.
    requested = []
    no_default = bool(maturin.get("no-default-features", False))
    if not no_default:
        requested.extend(cargo_features.get("default", []))
    requested.extend(maturin.get("features", []))

    # PyO3 extension-module is required for an importable Python extension.
    # It is valid as a Cargo dependency feature even if not declared as a
    # package-level feature in [features].
    if "pyo3/extension-module" not in requested:
        requested.append("pyo3/extension-module")
    requested = list(dict.fromkeys(requested))

    flags = []
    if no_default:
        flags.append("--no-default-features")
    if requested:
        flags.extend(["--features", ",".join(requested)])

    # Detect abi3 feature declarations and compare numerically (not as strings).
    scan = list(requested)
    for feature in list(requested):
        values = cargo_features.get(feature, [])
        if isinstance(values, list):
            scan.extend(values)

    abi3_min = None
    for feature in scan:
        match = re.search(r"(?:^|/)abi3-py(\d+)$", feature)
        if match:
            value = int(match.group(1))
            abi3_min = value if abi3_min is None else min(abi3_min, value)
    if abi3_min is None and any(
        feature in ("abi3", "pyo3/abi3") for feature in scan
    ):
        abi3_min = 37

    module = maturin.get("module-name", lib["name"])
    if not isinstance(module, str) or not re.fullmatch(
        r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module
    ):
        raise RuntimeError(f"Invalid or unsupported maturin module-name: {module!r}")

    python_source = maturin.get("python-source", ".")
    python_root = (source / python_source).resolve()
    source_root = source.resolve()
    if python_root != source_root and source_root not in python_root.parents:
        raise RuntimeError("maturin.python-source points outside the extracted sdist")

    package_root = python_root / module.split(".", 1)[0]
    if not package_root.is_dir():
        raise RuntimeError(
            f"Expected Python package directory {package_root}. "
            "This builder requires a package directory matching the first module-name component."
        )

    lock_files = [manifest.parent / "Cargo.lock", source / "Cargo.lock"]
    return {
        "manifest": manifest,
        "crate_name": lib["name"],
        "module": module,
        "python_root": python_root,
        "package_root": package_root,
        "cargo_flags": flags,
        "abi3_min": abi3_min,
        "locked": any(path.is_file() for path in lock_files),
    }


def find_chaquopy_libpython(python: str, abi: str, work: Path) -> Path:
    base = "https://chaquo.com/maven-central/com/chaquo/python/target/"
    index = fetch(base).decode("utf-8", "replace")
    matches = set(re.findall(
        r'href="(' + re.escape(python) + r'\.\d+-\d+)/"', index
    ))
    if not matches:
        raise RuntimeError(f"Chaquopy target not found for Python {python}")

    def version_key(value: str):
        return tuple(int(part) for part in re.split(r"[.-]", value))

    version = max(matches, key=version_key)
    archive_bytes = fetch(f"{base}{version}/target-{version}-{abi}.zip")
    target_dir = work / "chaquopy-target"
    target_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        candidates = [
            name for name in archive.namelist()
            if name.endswith(f"libpython{python}.so")
        ]
        if len(candidates) != 1:
            raise RuntimeError(
                f"Expected one libpython{python}.so in Chaquopy target; found {candidates}"
            )
        member = PurePosixPath(candidates[0])
        if member.is_absolute() or ".." in member.parts:
            raise RuntimeError("Unsafe member path in Chaquopy target archive")
        archive.extract(candidates[0], target_dir)
        libpython = (target_dir / Path(*member.parts)).resolve()

    if not libpython.is_file():
        raise RuntimeError("Extracted Chaquopy libpython is missing")
    print(f"Chaquopy target: {version}")
    return libpython.parent


def create_wheel(source: Path, plan: dict, extension: Path, package: str,
                 version: str, python: str, abi_tag: str, output_dir: Path) -> Path:
    normalized = re.sub(r"[-_.]+", "_", package)
    dist_info = f"{normalized}-{version}.dist-info"
    py_tag = python.replace(".", "")
    if plan["abi3_min"] is not None:
        wheel_tag = f"cp{plan['abi3_min']}-abi3-{abi_tag}"
    else:
        wheel_tag = f"cp{py_tag}-cp{py_tag}-{abi_tag}"

    output_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = output_dir / f"{normalized}-{version}-{wheel_tag}.whl"
    record_rows = []

    def add(archive: zipfile.ZipFile, name: str, data: bytes):
        archive.writestr(name, data)
        digest = base64.urlsafe_b64encode(
            hashlib.sha256(data).digest()
        ).rstrip(b"=").decode("ascii")
        record_rows.append(f"{name},sha256={digest},{len(data)}")

    extension_name = plan["module"].replace(".", "/") + ".so"
    with zipfile.ZipFile(
        wheel_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
    ) as archive:
        for path in sorted(plan["package_root"].rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in (".pyc", ".so"):
                continue
            arcname = path.relative_to(plan["python_root"]).as_posix()
            add(archive, arcname, path.read_bytes())

        add(archive, extension_name, extension.read_bytes())

        pkg_info = source / "PKG-INFO"
        if not pkg_info.is_file():
            raise RuntimeError("sdist does not contain PKG-INFO")
        add(archive, f"{dist_info}/METADATA", pkg_info.read_bytes())

        wheel_metadata = (
            "Wheel-Version: 1.0\n"
            "Generator: slavshell-android-wheel-builder 2.1\n"
            "Root-Is-Purelib: false\n"
            f"Tag: {wheel_tag}\n"
        ).encode("utf-8")
        add(archive, f"{dist_info}/WHEEL", wheel_metadata)

        for license_name in ("LICENSE", "LICENSE.txt", "COPYING"):
            license_path = source / license_name
            if license_path.is_file():
                add(
                    archive,
                    f"{dist_info}/licenses/{license_name}",
                    license_path.read_bytes(),
                )
                break

        record_rows.append(f"{dist_info}/RECORD,,")
        archive.writestr(f"{dist_info}/RECORD", "\n".join(record_rows) + "\n")

    with zipfile.ZipFile(wheel_path) as archive:
        bad_member = archive.testzip()
        if bad_member:
            wheel_path.unlink(missing_ok=True)
            raise RuntimeError(f"Wheel archive integrity check failed: {bad_member}")
        names = set(archive.namelist())
        if extension_name not in names or f"{dist_info}/METADATA" not in names:
            wheel_path.unlink(missing_ok=True)
            raise RuntimeError("Wheel is missing its extension module or METADATA")

    return wheel_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--package", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--python", default="3.11")
    parser.add_argument("--abi", choices=tuple(ABIS), required=True)
    parser.add_argument("--out", default="dist")
    parser.add_argument(
        "--env", action="append", default=[], metavar="KEY=VALUE",
        help="Additional build environment variable; may be repeated",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not re.fullmatch(r"\d+\.\d+", args.python):
        parser.error("--python must be MAJOR.MINOR, for example 3.11")

    abi = ABIS[args.abi]
    with tempfile.TemporaryDirectory(prefix="slavshell-wheel-") as temp:
        work = Path(temp)
        source = fetch_sdist(args.package, args.version, work)
        plan = parse_plan(source)

        print("Build plan:")
        for key in ("crate_name", "module", "cargo_flags", "abi3_min", "locked"):
            print(f"  {key}: {plan[key]}")
        if args.dry_run:
            return

        ndk_value = next((
            os.environ.get(key) for key in (
                "ANDROID_NDK_HOME", "ANDROID_NDK_ROOT", "ANDROID_NDK_LATEST_HOME"
            ) if os.environ.get(key)
        ), None)
        if not ndk_value:
            raise RuntimeError("Android NDK not found; set ANDROID_NDK_HOME")

        ndk = Path(ndk_value)
        toolchain_bin = (
            ndk / "toolchains/llvm/prebuilt/linux-x86_64/bin"
        )
        clang = toolchain_bin / abi["clang"]
        clangxx = toolchain_bin / abi["clangxx"]
        for executable in (clang, clangxx, toolchain_bin / "llvm-ar",
                           toolchain_bin / "llvm-strip",
                           toolchain_bin / "llvm-readelf",
                           toolchain_bin / "llvm-nm"):
            if not executable.is_file():
                raise RuntimeError(f"Required NDK tool is missing: {executable}")

        libpython_dir = find_chaquopy_libpython(args.python, args.abi, work)
        pyo3_config = work / "pyo3.cfg"
        pyo3_config.write_text("\n".join([
            "implementation=CPython",
            f"version={args.python}",
            "shared=true",
            f"abi3={'true' if plan['abi3_min'] is not None else 'false'}",
            f"lib_name=python{args.python}",
            f"lib_dir={libpython_dir}",
            f"pointer_width={abi['pointer_width']}",
            "build_flags=",
            "suppress_build_script_link_lines=false",
            "",
        ]), encoding="utf-8")

        target = abi["rust_target"]
        env = os.environ.copy()
        env["PATH"] = str(toolchain_bin) + os.pathsep + env.get("PATH", "")
        env["PYO3_CONFIG_FILE"] = str(pyo3_config)
        env["CARGO_TARGET_DIR"] = str(work / "cargo-target")
        env[f"CARGO_TARGET_{target.upper().replace('-', '_')}_LINKER"] = str(clang)
        env[f"CC_{target.replace('-', '_')}"] = str(clang)
        env[f"CXX_{target.replace('-', '_')}"] = str(clangxx)
        env[f"AR_{target.replace('-', '_')}"] = str(toolchain_bin / "llvm-ar")

        # Android uses bionic; do not add a separate -lpthread dependency.
        env["CFLAGS"] = (env.get("CFLAGS", "") + " -D__ANDROID_API__=21").strip()
        env["CXXFLAGS"] = (env.get("CXXFLAGS", "") + " -D__ANDROID_API__=21").strip()
        env["RUSTFLAGS"] = (
            env.get("RUSTFLAGS", "") + " -C link-arg=-static-libstdc++"
        ).strip()

        for item in args.env:
            key, separator, value = item.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise RuntimeError(f"Invalid --env {item!r}; expected KEY=VALUE")
            env[key] = value

        command = [
            "cargo", "build", "--release", "--lib",
            "--target", target,
            "--manifest-path", str(plan["manifest"]),
        ] + plan["cargo_flags"]
        if plan["locked"]:
            command.append("--locked")
        run(command, cwd=source, env=env)

        extension = (
            Path(env["CARGO_TARGET_DIR"]) / target / "release"
            / f"lib{plan['crate_name']}.so"
        )
        if not extension.is_file():
            raise RuntimeError(f"Cargo did not produce expected extension: {extension}")

        run([str(toolchain_bin / "llvm-strip"), "--strip-unneeded", str(extension)],
            cwd=source, env=env)

        readelf = str(toolchain_bin / "llvm-readelf")
        nm = str(toolchain_bin / "llvm-nm")
        elf_header = subprocess.check_output(
            [readelf, "-h", str(extension)], text=True
        )
        dynamic = subprocess.check_output(
            [readelf, "-d", str(extension)], text=True
        )
        defined = subprocess.check_output(
            [nm, "-D", "--defined-only", str(extension)], text=True
        )
        undefined = subprocess.check_output(
            [nm, "-D", "--undefined-only", str(extension)], text=True
        )

        if abi["elf_machine"] not in elf_header:
            raise RuntimeError(f"Wrong ELF architecture for {args.abi}:\n{elf_header}")
        init_symbol = "PyInit_" + plan["module"].split(".")[-1]
        if init_symbol not in defined:
            raise RuntimeError(f"Missing extension init symbol: {init_symbol}")
        if "libc++_shared.so" in dynamic:
            raise RuntimeError("Extension has an unwanted libc++_shared.so dependency")

        unresolved_rtti = [
            line for line in undefined.splitlines()
            if re.search(r"\b_Z(?:TI|TV)St", line)
        ]
        if unresolved_rtti:
            raise RuntimeError(
                "Unresolved C++ standard-library RTTI symbols:\n"
                + "\n".join(unresolved_rtti)
            )

        # A PyO3 extension built with extension-module normally resolves Python
        # symbols from the host interpreter; libpython need not be DT_NEEDED.
        print(f"ELF checks passed: {args.abi}; {init_symbol}; no libc++_shared.so")

        wheel = create_wheel(
            source, plan, extension, args.package, args.version,
            args.python, abi["wheel_tag"], Path(args.out).resolve()
        )
        print(f"SUCCESS: {wheel} ({wheel.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    try:
        main()
    except (
        OSError, RuntimeError, subprocess.CalledProcessError,
        urllib.error.URLError, tarfile.TarError, zipfile.BadZipFile,
        json.JSONDecodeError,
    ) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
