#!/usr/bin/env python3
"""Собирает Android-колесо Rust/PyO3-пакета (maturin) для Chaquopy без maturin и без сборщика Chaquopy.

Схема: исходники с PyPI -> PYO3_CONFIG_FILE (описание целевого Python без интерпретатора) -> cargo build с линкером
из Android NDK и libpython из пакета Chaquopy -> сборка колеса вручную с платформенным тегом android_21_<abi>.
Читает pyproject.toml так же, как maturin: manifest-path, python-source, module-name, features, abi3."""
import argparse, base64, hashlib, io, json, os, re, subprocess, sys, tarfile, tempfile, urllib.request, zipfile
import tomllib

ABIS = {
    "armeabi-v7a": dict(rust="armv7-linux-androideabi", clang="armv7a-linux-androideabi21-clang", tag="android_21_armeabi_v7a", ptr=32, readelf="ARM"),
    "arm64-v8a": dict(rust="aarch64-linux-android", clang="aarch64-linux-android21-clang", tag="android_21_arm64_v8a", ptr=64, readelf="AArch64"),
}
UA = {"User-Agent": "slavshell-wheels/1.2"}


def get(url, limit=400 * 1024 * 1024):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as f:
        return f.read(limit)


def run(cmd, **kw):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def chaquopy_libpython(pyver, abi, work):
    base = "https://chaquo.com/maven-central/com/chaquo/python/target/"
    idx = get(base).decode()
    vers = sorted({m for m in re.findall(r'href="(%s\.\d+-\d+)/"' % re.escape(pyver), idx)},
                  key=lambda v: [int(x) for x in re.split(r"[.-]", v)])
    if not vers:
        sys.exit("На chaquo.com нет пакета target для Python %s" % pyver)
    ver = vers[-1]
    z = zipfile.ZipFile(io.BytesIO(get(f"{base}{ver}/target-{ver}-{abi}.zip")))
    names = [n for n in z.namelist() if n.endswith("libpython%s.so" % pyver)]
    if not names:
        sys.exit("В target-%s-%s.zip нет libpython%s.so" % (ver, abi, pyver))
    z.extract(names[0], work)
    print("libpython из Chaquopy target", ver)
    return os.path.dirname(os.path.join(work, names[0]))


def fetch_sdist(package, version, work):
    meta = json.loads(get(f"https://pypi.org/pypi/{package}/{version}/json"))
    sd = [u for u in meta["urls"] if u["packagetype"] == "sdist"][0]
    data = get(sd["url"])
    if hashlib.sha256(data).hexdigest() != sd["digests"]["sha256"]:
        sys.exit("контрольная сумма sdist не совпала")
    tarfile.open(fileobj=io.BytesIO(data), mode="r:gz").extractall(work)
    roots = [d for d in os.listdir(work) if os.path.isfile(os.path.join(work, d, "pyproject.toml"))]
    if len(roots) != 1:
        sys.exit("не удалось найти корень исходников с pyproject.toml")
    return os.path.join(work, roots[0])


def plan_build(src):
    """Путь к манифесту, набор features (без extension-module), признак abi3."""
    pyproj = tomllib.load(open(os.path.join(src, "pyproject.toml"), "rb"))
    mt = pyproj.get("tool", {}).get("maturin", {})
    manifest = os.path.join(src, mt.get("manifest-path", "Cargo.toml"))
    cargo = tomllib.load(open(manifest, "rb"))
    feats = cargo.get("features", {})
    ext = {k for k, v in feats.items() if any("extension-module" in x for x in v)} | {"pyo3/extension-module"}
    default = [f for f in feats.get("default", []) if f not in ext]
    extra = [f for f in mt.get("features", []) if f not in ext]
    chosen = sorted(set(default + extra))
    abi3 = None
    for x in chosen + [x for f in chosen for x in feats.get(f, [])]:
        m = re.search(r"abi3-py(\d+)$", x)
        if m:
            abi3 = m.group(1) if abi3 is None else min(abi3, m.group(1))
    if abi3 is None and any(x == "abi3" or x.endswith("pyo3/abi3") for x in chosen + [x for f in chosen for x in feats.get(f, [])]):
        abi3 = "37"
    flags = []
    if feats.get("default") or extra:
        # extension-module отключаем: на Android расширение должно явно линковаться с libpython
        flags = ["--no-default-features"] + (["--features", ",".join(chosen)] if chosen else [])
    return {"manifest": manifest, "lib": cargo["lib"]["name"], "module": mt.get("module-name", cargo["lib"]["name"]),
            "pysrc": mt.get("python-source", "."), "flags": flags, "abi3": abi3,
            "locked": os.path.isfile(os.path.join(os.path.dirname(manifest), "Cargo.lock")) or os.path.isfile(os.path.join(src, "Cargo.lock"))}


def make_wheel(src, pysrc, top, module, soname, so, package, version, python, abi_tag, outdir, abi3=None):
    """Собирает колесо вручную: python-пакет из исходников + нативная библиотека + dist-info с RECORD."""
    name = re.sub(r"[-_.]+", "_", package)
    dist = "%s-%s.dist-info" % (name, version)
    py = python.replace(".", "")
    tag = ("cp%s-abi3-%s" % (abi3, abi_tag)) if abi3 else ("cp%s-cp%s-%s" % (py, py, abi_tag))
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, "%s-%s-%s.whl" % (name, version, tag))
    rec = []

    def add(zf, arc, payload):
        zf.writestr(arc, payload)
        h = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode()
        rec.append("%s,sha256=%s,%d" % (arc, h, len(payload)))

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        pkgroot = os.path.join(src, pysrc, top)
        for dp, dn, fns in os.walk(pkgroot):
            dn[:] = [d for d in dn if d != "__pycache__"]
            for f in fns:
                if f.endswith((".pyc", ".so")):
                    continue
                full = os.path.join(dp, f)
                add(zf, os.path.relpath(full, os.path.join(src, pysrc)).replace(os.sep, "/"), open(full, "rb").read())
        add(zf, "%s/%s.so" % (module.rsplit(".", 1)[0].replace(".", "/"), soname), open(so, "rb").read())
        add(zf, dist + "/METADATA", open(os.path.join(src, "PKG-INFO"), "rb").read())
        add(zf, dist + "/WHEEL", ("Wheel-Version: 1.0\nGenerator: slavshell-wheels\nRoot-Is-Purelib: false\nTag: %s\n" % tag).encode())
        lic = os.path.join(src, "LICENSE")
        if os.path.isfile(lic):
            add(zf, dist + "/licenses/LICENSE", open(lic, "rb").read())
        rec.append(dist + "/RECORD,,")
        zf.writestr(dist + "/RECORD", "\n".join(rec) + "\n")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--python", default="3.11")
    ap.add_argument("--abi", required=True, choices=ABIS)
    ap.add_argument("--out", default="dist")
    ap.add_argument("--env", action="append", default=[], help="доп. переменные сборки KEY=VALUE")
    ap.add_argument("--dry-run", action="store_true", help="только показать план сборки")
    a = ap.parse_args()
    cfg = ABIS[a.abi]
    work = tempfile.mkdtemp(prefix="wheel-")
    src = fetch_sdist(a.package, a.version, work)
    plan = plan_build(src)
    print("план сборки:", {k: plan[k] for k in ("manifest", "lib", "module", "pysrc", "flags", "abi3", "locked")})
    if a.dry_run:
        return
    ndk = next((os.environ[k] for k in ("ANDROID_NDK_LATEST_HOME", "ANDROID_NDK_HOME", "ANDROID_NDK_ROOT") if os.environ.get(k)), None)
    if not ndk:
        sys.exit("не найден Android NDK (ANDROID_NDK_LATEST_HOME)")
    bindir = os.path.join(ndk, "toolchains", "llvm", "prebuilt", "linux-x86_64", "bin")
    libdir = chaquopy_libpython(a.python, a.abi, work)
    libname, module, pysrc = plan["lib"], plan["module"], plan["pysrc"]
    top, soname = module.split(".")[0], module.split(".")[-1]

    pyo3cfg = os.path.join(work, "pyo3.cfg")
    open(pyo3cfg, "w").write("\n".join([
        "implementation=CPython", "version=" + a.python, "shared=true", "abi3=" + ("true" if plan["abi3"] else "false"),
        "lib_name=python" + a.python, "lib_dir=" + libdir, "pointer_width=%d" % cfg["ptr"],
        "build_flags=", "suppress_build_script_link_lines=false", ""]))

    triple = cfg["rust"]
    up = triple.upper().replace("-", "_")
    env = dict(os.environ)
    env["PATH"] = bindir + os.pathsep + env["PATH"]
    env["PYO3_CONFIG_FILE"] = pyo3cfg
    env["CARGO_TARGET_%s_LINKER" % up] = os.path.join(bindir, cfg["clang"])
    env["CC_" + triple.replace("-", "_")] = os.path.join(bindir, cfg["clang"])
    env["CXX_" + triple.replace("-", "_")] = os.path.join(bindir, cfg["clang"] + "++")
    env["AR_" + triple.replace("-", "_")] = os.path.join(bindir, "llvm-ar")
    # КЛЮЧЕВОЕ ИСПРАВЛЕНИЕ: передаём флаги C++ компилятору для onig_sys / tokenizers
    env["CFLAGS"] = "-D__ANDROID_API__=21 -lpthread"
    env["CXXFLAGS"] = "-D__ANDROID_API__=21 -lpthread"
    env["CARGO_TARGET_DIR"] = os.path.join(work, "target")
    for kv in a.env:
        k, _, v = kv.partition("=")
        env[k] = v
    cmd = ["cargo", "build", "--release", "--lib", "--target", triple, "--manifest-path", plan["manifest"]] + plan["flags"]
    if plan["locked"]:
        cmd.append("--locked")
    run(cmd, cwd=src, env=env)

    so = os.path.join(env["CARGO_TARGET_DIR"], triple, "release", "lib%s.so" % libname)
    if not os.path.isfile(so):
        sys.exit("cargo не создал " + so)
    run([os.path.join(bindir, "llvm-strip"), "--strip-unneeded", so])

    hdr = subprocess.check_output([os.path.join(bindir, "llvm-readelf"), "-h", so], text=True)
    dyn = subprocess.check_output([os.path.join(bindir, "llvm-readelf"), "-d", so], text=True)
    syms = subprocess.check_output([os.path.join(bindir, "llvm-nm"), "-D", "--defined-only", so], text=True)
    assert cfg["readelf"] in hdr, "не та архитектура:\n" + hdr
    assert "libpython%s.so" % a.python in dyn, "нет зависимости от libpython:\n" + dyn
    assert "PyInit_" + soname in syms, "нет символа PyInit_%s" % soname
    print("проверки ELF пройдены: архитектура, libpython, PyInit_%s" % soname)
    if "libc++_shared.so" in dyn:
        print("ВНИМАНИЕ: библиотека требует libc++_shared.so, на телефоне её может не быть")

    out = make_wheel(src, pysrc, top, module, soname, so, a.package, a.version, a.python, cfg["tag"], a.out, plan["abi3"])
    print("Готово:", out, os.path.getsize(out) // 1024, "КБ")


if __name__ == "__main__":
    main()