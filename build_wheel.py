#!/usr/bin/env python3
"""Build a PyO3/maturin-style Android wheel for Chaquopy."""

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
import urllib.request
import urllib.error
import zipfile

try:
    import tomllib
except ImportError:
    print("Python 3.11+ is required.", file=sys.stderr)
    raise


ABIS = {
    "armeabi-v7a": {
        "rust": "armv7-linux-androideabi",
        "clang": "armv7a-linux-androideabi21-clang",
        "tag": "android_21_armeabi_v7a",
        "pointer_width": 32,
        "elf_machine": "ARM",
    },
    "arm64-v8a": {
        "rust": "aarch64-linux-android",
        "clang": "aarch64-linux-android21-clang",
        "tag": "android_21_arm64_v8a",
        "pointer_width": 64,
        "elf_machine": "AArch64",
    },
}

USER_AGENT = "slavshell-android-wheel-builder/2.1"
MAX_DOWNLOAD = 500 * 1024 * 1024


def download(url: str, limit: int = MAX_DOWNLOAD) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT}
    )

    with urllib.request.urlopen(req, timeout=180) as response:
        data = response.read(limit + 1)

    if len(data) > limit:
        raise RuntimeError(
            f"Download exceeds size limit ({limit} bytes): {url}"
        )

    return data


def run(cmd, *, cwd=None, env=None):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        check=True
    )


def safe_extract_sdist(data: bytes, destination: Path) -> Path:
    """Safely extract a PyPI source archive."""

    destination.mkdir(parents=True, exist_ok=True)

    with tarfile.open(
        fileobj=io.BytesIO(data),
        mode="r:gz"
    ) as archive:

        root = destination.resolve()
        members = archive.getmembers()

        for member in members:
            name = PurePosixPath(member.name)

            if name.is_absolute() or ".." in name.parts:
                raise RuntimeError(
                    f"Unsafe path in source archive: {member.name}"
                )

            target = (
                destination / Path(*name.parts)
            ).resolve()

            if target != root and root not in target.parents:
                raise RuntimeError(
                    f"Unsafe extraction target: {member.name}"
                )

            if member.issym() or member.islnk() or member.isdev():
                raise RuntimeError(
                    f"Links/devices are not allowed: {member.name}"
                )

        try:
            archive.extractall(
                destination,
                members=members,
                filter="data"
            )
        except TypeError:
            archive.extractall(
                destination,
                members=members
            )

    candidates = [
        p
        for p in destination.iterdir()
        if p.is_dir() and (p / "pyproject.toml").is_file()
    ]

    if not candidates:
        candidates = [
            p.parent
            for p in destination.rglob("pyproject.toml")
            if p.is_file()
        ]

    if len(candidates) != 1:
        raise RuntimeError(
            "Expected exactly one pyproject.toml, "
            f"found {len(candidates)}"
        )

    return candidates[0]


def fetch_sdist(package: str, version: str, work: Path) -> Path:
    url = f"https://pypi.org/pypi/{package}/{version}/json"

    metadata = json.loads(download(url))

    sdists = [
        item
        for item in metadata.get("urls", [])
        if item.get("packagetype") == "sdist"
    ]

    if len(sdists) != 1:
        raise RuntimeError(
            f"Expected one sdist for {package}=={version}, "
            f"found {len(sdists)}"
        )

    sdist = sdists[0]
    payload = download(sdist["url"])

    actual = hashlib.sha256(payload).hexdigest()
    expected = sdist.get("digests", {}).get("sha256")

    if not expected or actual != expected:
        raise RuntimeError(
            f"SHA256 mismatch for {sdist['filename']}"
        )

    print(f"Downloaded source: {sdist['filename']}")

    return safe_extract_sdist(
        payload,
        work / "source"
    )


def parse_build_plan(src: Path) -> dict:
    pyproject = tomllib.loads(
        (src / "pyproject.toml").read_text("utf-8")
    )

    tool = (
        pyproject
        .get("tool", {})
        .get("maturin", {})
    )

    manifest = (
        src / tool.get("manifest-path", "Cargo.toml")
    ).resolve()

    if not manifest.is_file():
        raise RuntimeError(
            f"Cargo manifest not found: {manifest}"
        )

    cargo = tomllib.loads(
        manifest.read_text("utf-8")
    )

    lib = cargo.get("lib")

    if not isinstance(lib, dict) or not lib.get("name"):
        raise RuntimeError(
            "Cargo.toml must contain [lib] with an explicit name"
        )

    features = cargo.get("features", {})

    if not isinstance(features, dict):
        raise RuntimeError(
            "Cargo [features] must be a table"
        )

    no_default = bool(
        tool.get("no-default-features", False)
    )

    requested = (
        []
        if no_default
        else list(features.get("default", []))
    )

    maturin_features = tool.get("features", [])

    if (
        isinstance(maturin_features, str)
        or not isinstance(maturin_features, list)
    ):
        raise RuntimeError(
            "tool.maturin.features must be an array"
        )

    requested += maturin_features

    aliases = [
        name
        for name, values in features.items()
        if (
            isinstance(values, list)
            and "pyo3/extension-module" in values
        )
    ]

    if not any(alias in requested for alias in aliases):
        if "pyo3/extension-module" not in requested:
            requested.append("pyo3/extension-module")

    requested = list(dict.fromkeys(requested))

    flags = []

    if no_default:
        flags.append("--no-default-features")

    if requested:
        flags += [
            "--features",
            ",".join(requested)
        ]

    abi3_min = None
    scan = list(requested)

    for feature in list(requested):
        values = features.get(feature, [])

        if isinstance(values, list):
            scan.extend(values)

    for feature in scan:
        match = re.search(
            r"(?:^|/)abi3-py(\d+)$",
            feature
        )

        if match:
            value = int(match.group(1))

            abi3_min = (
                value
                if abi3_min is None
                else min(abi3_min, value)
            )

    if (
        any(x in ("pyo3/abi3", "abi3") for x in scan)
        and abi3_min is None
    ):
        abi3_min = 37

    module = tool.get(
        "module-name",
        lib["name"]
    )

    if (
        not isinstance(module, str)
        or not re.fullmatch(
            r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*",
            module
        )
    ):
        raise RuntimeError(
            f"Invalid maturin module-name: {module!r}"
        )

    python_source = tool.get(
        "python-source",
        "."
    )

    pysrc = (
        src / python_source
    ).resolve()

    if (
        pysrc != src.resolve()
        and src.resolve() not in pysrc.parents
    ):
        raise RuntimeError(
            "tool.maturin.python-source points outside sdist"
        )

    package_root = (
        pysrc / module.split(".", 1)[0]
    )

    if not package_root.is_dir():
        raise RuntimeError(
            f"Python package directory not found: {package_root}"
        )

    lock_candidates = [
        manifest.parent / "Cargo.lock",
        src / "Cargo.lock"
    ]

    return {
        "manifest": manifest,
        "crate": lib["name"],
        "module": module,
        "python_source": pysrc,
        "flags": flags,
        "abi3_min": abi3_min,
        "locked": any(
            p.is_file()
            for p in lock_candidates
        ),
        "package_root": package_root,
    }


def find_chaquopy_libpython(
    pyver: str,
    abi: str,
    work: Path
) -> Path:

    base = (
        "https://chaquo.com/maven-central/"
        "com/chaquo/python/target/"
    )

    index = download(base).decode(
        "utf-8",
        "replace"
    )

    versions = re.findall(
        r'href="(' + re.escape(pyver) + r'\.\d+-\d+)/"',
        index
    )

    if not versions:
        raise RuntimeError(
            f"No Chaquopy target artifact for Python {pyver}"
        )

    def version_key(value):
        return tuple(
            int(part)
            for part in re.split(r"[.-]", value)
        )

    version = max(
        set(versions),
        key=version_key
    )

    archive_url = (
        f"{base}{version}/target-{version}-{abi}.zip"
    )

    archive_data = download(archive_url)

    target_dir = work / "chaquopy-target"
    target_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(
        io.BytesIO(archive_data)
    ) as archive:

        matches = [
            name
            for name in archive.namelist()
            if (
                name.endswith(f"/libpython{pyver}.so")
                or name == f"libpython{pyver}.so"
            )
        ]

        if len(matches) != 1:
            raise RuntimeError(
                "Expected exactly one libpython, "
                f"found {matches}"
            )

        member = matches[0]
        path = PurePosixPath(member)

        if path.is_absolute() or ".." in path.parts:
            raise RuntimeError(
                "Unsafe path in Chaquopy archive"
            )

        archive.extract(member, target_dir)

        result = (
            target_dir / member
        ).resolve()

    print(
        f"Using Chaquopy target {version}: {result}"
    )

    return result.parent


def build_wheel(
    src: Path,
    plan: dict,
    so_path: Path,
    package: str,
    version: str,
    python: str,
    abi_tag: str,
    outdir: Path
) -> Path:

    normalized = re.sub(
        r"[-_.]+",
        "_",
        package
    )

    dist_info = f"{normalized}-{version}.dist-info"

    py_tag = python.replace(".", "")

    if plan["abi3_min"]:
        abi_tag_part = (
            f"cp{plan['abi3_min']}-abi3"
        )
    else:
        abi_tag_part = (
            f"cp{py_tag}-cp{py_tag}"
        )

    wheel_tag = f"{abi_tag_part}-{abi_tag}"

    outdir.mkdir(
        parents=True,
        exist_ok=True
    )

    output = (
        outdir /
        f"{normalized}-{version}-{wheel_tag}.whl"
    )

    records = []

    def add(zf, archive_name: str, data: bytes):
        zf.writestr(
            archive_name,
            data
        )

        digest = base64.urlsafe_b64encode(
            hashlib.sha256(data).digest()
        ).rstrip(b"=").decode()

        records.append(
            f"{archive_name},sha256={digest},{len(data)}"
        )

    module_path = (
        plan["module"].replace(".", "/") + ".so"
    )

    with zipfile.ZipFile(
        output,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6
    ) as zf:

        root = plan["package_root"]

        for file in sorted(root.rglob("*")):
            if not file.is_file():
                continue

            if "__pycache__" in file.parts:
                continue

            if file.suffix in {".pyc", ".so"}:
                continue

            archive_name = (
                file.relative_to(
                    plan["python_source"]
                ).as_posix()
            )

            add(
                zf,
                archive_name,
                file.read_bytes()
            )

        add(
            zf,
            module_path,
            so_path.read_bytes()
        )

        metadata_file = src / "PKG-INFO"

        if not metadata_file.is_file():
            raise RuntimeError(
                "sdist is missing PKG-INFO"
            )

        add(
            zf,
            f"{dist_info}/METADATA",
            metadata_file.read_bytes()
        )

        wheel_metadata = (
            "Wheel-Version: 1.0\n"
            "Generator: slavshell-android-wheel-builder 2.1\n"
            "Root-Is-Purelib: false\n"
            f"Tag: {wheel_tag}\n"
        ).encode()

        add(
            zf,
            f"{dist_info}/WHEEL",
            wheel_metadata
        )

        for license_name in (
            "LICENSE",
            "LICENSE.txt",
            "COPYING"
        ):

            license_file = src / license_name

            if license_file.is_file():
                add(
                    zf,
                    f"{dist_info}/licenses/{license_name}",
                    license_file.read_bytes()
                )
                break

        records.append(
            f"{dist_info}/RECORD,,"
        )

        zf.writestr(
            f"{dist_info}/RECORD",
            "\n".join(records) + "\n"
        )

    with zipfile.ZipFile(output) as check:
        bad = check.testzip()

        if bad:
            output.unlink(missing_ok=True)
            raise RuntimeError(
                f"Corrupt wheel member: {bad}"
            )

        names = set(check.namelist())

        if (
            module_path not in names
            or f"{dist_info}/METADATA" not in names
        ):
            output.unlink(missing_ok=True)
            raise RuntimeError(
                "Wheel is missing extension or METADATA"
            )

    return output


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--package",
        required=True
    )

    parser.add_argument(
        "--version",
        required=True
    )

    parser.add_argument(
        "--python",
        default="3.11"
    )

    parser.add_argument(
        "--abi",
        required=True,
        choices=ABIS
    )

    parser.add_argument(
        "--out",
        default="dist"
    )

    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    if not re.fullmatch(
        r"\d+\.\d+",
        args.python
    ):
        parser.error(
            "--python must be MAJOR.MINOR, e.g. 3.11"
        )

    cfg = ABIS[args.abi]

    with tempfile.TemporaryDirectory(
        prefix="slavshell-wheel-"
    ) as tmp:

        work = Path(tmp)

        print("Downloading source archive...")
        src = fetch_sdist(
            args.package,
            args.version,
            work
        )

        print("Analyzing Cargo project...")
        plan = parse_build_plan(src)

        print("Build plan:")

        for key in (
            "crate",
            "module",
            "flags",
            "abi3_min",
            "locked"
        ):
            print(
                f"  {key}: {plan[key]}"
            )

        if plan["abi3_min"]:
            digits = str(plan["abi3_min"])
            need = (int(digits[0]), int(digits[1:]))
            have = tuple(int(x) for x in args.python.split("."))

            if need > have:
                raise RuntimeError(
                    f"Package needs abi3 >= {need[0]}.{need[1]}, "
                    f"but target Python is {args.python}"
                )

        if args.dry_run:
            return

        ndk = next(
            (
                os.environ.get(key)
                for key in (
                    "ANDROID_NDK_HOME",
                    "ANDROID_NDK_ROOT",
                    "ANDROID_NDK_LATEST_HOME"
                )
                if os.environ.get(key)
            ),
            None
        )

        if not ndk:
            raise RuntimeError(
                "Android NDK not found. "
                "Set ANDROID_NDK_HOME."
            )

        ndk = Path(ndk)

        host_tag = "linux-x86_64"

        bin_dir = (
            ndk /
            "toolchains/llvm/prebuilt" /
            host_tag /
            "bin"
        )

        clang = bin_dir / cfg["clang"]

        if not clang.is_file():
            raise RuntimeError(
                f"NDK clang wrapper not found: {clang}"
            )

        print("Downloading Chaquopy target...")
        lib_dir = find_chaquopy_libpython(
            args.python,
            args.abi,
            work
        )

        pyo3_config = work / "pyo3.cfg"

        pyo3_config.write_text(
            "\n".join([
                "implementation=CPython",
                f"version={args.python}",
                "shared=true",
                (
                    "abi3=true"
                    if plan["abi3_min"]
                    else "abi3=false"
                ),
                f"lib_name=python{args.python}",
                f"lib_dir={lib_dir}",
                f"pointer_width={cfg['pointer_width']}",
                "build_flags=",
                "suppress_build_script_link_lines=false",
                ""
            ]),
            encoding="utf-8"
        )

        env = os.environ.copy()

        env["PATH"] = (
            str(bin_dir)
            + os.pathsep
            + env.get("PATH", "")
        )

        env["PYO3_CONFIG_FILE"] = str(
            pyo3_config
        )

        env["CARGO_TARGET_DIR"] = str(
            work / "target"
        )

        triple = cfg["rust"]

        target_key = (
            triple.upper().replace("-", "_")
        )

        env[
            f"CARGO_TARGET_{target_key}_LINKER"
        ] = str(clang)

        env[
            f"CC_{triple.replace('-', '_')}"
        ] = str(clang)

        cxx = (
            str(clang)
            .removesuffix("-clang")
            + "-clang++"
        )

        env[
            f"CXX_{triple.replace('-', '_')}"
        ] = cxx

        env[
            f"AR_{triple.replace('-', '_')}"
        ] = str(bin_dir / "llvm-ar")

        env["CFLAGS"] = (
            env.get("CFLAGS", "")
            + " -D__ANDROID_API__=21"
        ).strip()

        env["CXXFLAGS"] = (
            env.get("CXXFLAGS", "")
            + " -D__ANDROID_API__=21"
        ).strip()

        old_rustflags = env.get(
            "RUSTFLAGS",
            ""
        ).strip()

        # cc-rs by default links C++ deps against libc++_shared.so on Android.
        # -static-libstdc++ is ignored here (cargo links through the C driver),
        # so ask cc-rs for the static libc++ explicitly. libc++abi must follow it.
        env.setdefault(
            f"CXXSTDLIB_{triple.replace('-', '_')}",
            "c++_static"
        )

        env["RUSTFLAGS"] = (
            old_rustflags
            + " -C link-arg=-lc++abi"
        ).strip()

        for item in args.env:
            key, sep, value = item.partition("=")

            if (
                not sep
                or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*",
                    key
                )
            ):
                raise RuntimeError(
                    f"Invalid --env value: {item!r}"
                )

            env[key] = value

        command = [
            "cargo",
            "build",
            "--release",
            "--lib",
            "--target",
            triple,
            "--manifest-path",
            str(plan["manifest"])
        ] + plan["flags"]

        if plan["locked"]:
            command.append("--locked")

        print("Starting Cargo build...")
        run(
            command,
            cwd=src,
            env=env
        )

        so_path = (
            Path(env["CARGO_TARGET_DIR"])
            / triple
            / "release"
            / f"lib{plan['crate']}.so"
        )

        if not so_path.is_file():
            raise RuntimeError(
                f"Cargo did not produce: {so_path}"
            )

        strip = bin_dir / "llvm-strip"
        readelf = bin_dir / "llvm-readelf"
        nm = bin_dir / "llvm-nm"

        run([
            str(strip),
            "--strip-unneeded",
            str(so_path)
        ])

        header = subprocess.check_output(
            [str(readelf), "-h", str(so_path)],
            text=True
        )

        dynamic = subprocess.check_output(
            [str(readelf), "-d", str(so_path)],
            text=True
        )

        defined = subprocess.check_output(
            [
                str(nm),
                "-D",
                "--defined-only",
                str(so_path)
            ],
            text=True
        )

        undefined = subprocess.check_output(
            [
                str(nm),
                "-D",
                "--undefined-only",
                str(so_path)
            ],
            text=True
        )

        if cfg["elf_machine"] not in header:
            raise RuntimeError(
                f"Wrong ELF architecture:\n{header}"
            )

        init_symbol = (
            "PyInit_"
            + plan["module"].split(".")[-1]
        )

        if init_symbol not in {
            line.split()[-1]
            for line in defined.splitlines()
            if line.strip()
        }:
            raise RuntimeError(
                f"Missing Python init symbol: {init_symbol}"
            )

        if "libc++_shared.so" in dynamic:
            raise RuntimeError(
                "Extension depends on libc++_shared.so"
            )

        bad_rtti = [
            line
            for line in undefined.splitlines()
            if re.search(r"\b_Z(?:TI|TV)St", line)
        ]

        if bad_rtti:
            raise RuntimeError(
                "Unresolved C++ RTTI symbols:\n"
                + "\n".join(bad_rtti)
            )

        print(
            f"ELF checks passed: {args.abi}, "
            f"{init_symbol}"
        )

        wheel = build_wheel(
            src,
            plan,
            so_path,
            args.package,
            args.version,
            args.python,
            cfg["tag"],
            Path(args.out).resolve()
        )

        print(
            f"Built: {wheel} "
            f"({wheel.stat().st_size // 1024} KiB)"
        )


if __name__ == "__main__":
    try:
        main()

    except (
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        urllib.error.URLError
    ) as exc:

        print(
            f"ERROR: {exc}",
            file=sys.stderr
        )

        sys.exit(1)
