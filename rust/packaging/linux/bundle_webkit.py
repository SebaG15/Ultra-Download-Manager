#!/usr/bin/env python3
"""Bundle the complete WebKitGTK 4.1 + GTK3 runtime inside a Linux package root.

Every Linux package (`.deb`, portable `.tar.gz`, AppImage) shares the same
internal tree:

    <root>/usr/bin/ndm
    <root>/usr/bin/ndm-gui
    <root>/usr/lib/*.so*
    <root>/usr/lib/webkit2gtk-4.1/{WebKitWebProcess,WebKitNetworkProcess,...}
    <root>/usr/lib/webkit2gtk-4.1/injected-bundle/libwebkit2gtkinjectedbundle.so
    <root>/usr/lib/gio/modules/
    <root>/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/
    <root>/usr/lib/girepository-1.0/

`libwebkit2gtk-4.1.so.0` has its compiled-in ``/usr/lib/x86_64-linux-gnu/webkit2gtk-4.1``
path rewritten (same byte length, relative) to ``usr/lib/webkit2gtk-4.1``.
The launchers `cd` to the package root and export LD_LIBRARY_PATH plus the
GIO/GI/GdkPixbuf/WebKit paths, so the helpers resolve inside the package.

Usage:
    bundle_webkit.py bundle <root> [--webkit-from <extract-root>]
    bundle_webkit.py verify <root>
"""

import fnmatch
import os
import re
import shutil
import stat
import subprocess
import sys
from collections import deque
from pathlib import Path

MAX_GLIBC = (2, 35)
WEBKIT_REL = "usr/lib/webkit2gtk-4.1"
INJECTED_REL = "usr/lib/webkit2gtk-4.1/injected-bundle"
REQUIRED_WEBKIT_LIBS = (
    "libwebkit2gtk-4.1.so.0",
    "libjavascriptcoregtk-4.1.so.0",
    "libgtk-3.so.0",
    "libgdk-3.so.0",
    "libsoup-3.0.so.0",
    "libglib-2.0.so.0",
    "libgio-2.0.so.0",
    "libgobject-2.0.so.0",
)
WEBKIT_HELPERS_REQUIRED = ("WebKitWebProcess", "WebKitNetworkProcess")
WEBKIT_HELPERS_OPTIONAL = ("WebKitGPUProcess",)
INJECTED_BUNDLE = "libwebkit2gtkinjectedbundle.so"
REQUIRED_TYPELIBS = ("WebKit2-4.1.typelib", "Gtk-3.0.typelib", "Gio-2.0.typelib")

# Core OS / driver libraries that MUST come from the host. Everything else
# (WebKitGTK, JavaScriptCore, GTK3, GLib/GIO, GnuTLS, ...) is bundled.
EXCLUDED_EXACT = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libresolv.so.2",
        "libanl.so.1",
        "libutil.so.1",
        "libcrypt.so.1",
        "libmvec.so.1",
        "libBrokenLocale.so.1",
        "libthread_db.so.1",
        "libgcc_s.so.1",
        "libGL.so.1",
        "libGLX.so.0",
        "libGLdispatch.so.0",
        "libEGL.so.1",
        "libOpenGL.so.0",
        "libGLESv1_CM.so.1",
        "libGLESv2.so.2",
        "libglapi.so.0",
        "libgbm.so.1",
        "libdrm.so.2",
        "libvulkan.so.1",
        "libX11.so.6",
        "libX11-xcb.so.1",
        "libxcb.so.1",
        "libXau.so.6",
        "libXdmcp.so.6",
        "libICE.so.6",
        "libSM.so.6",
        "libasound.so.2",
        "libjack.so.0",
        "libpipewire-0.3.so.0",
        "libpulse.so.0",
        "libfontconfig.so.1",
        "libfreetype.so.6",
        "libexpat.so.1",
        "libz.so.1",
        "libuuid.so.1",
        "libp11-kit.so.0",
        "libgpg-error.so.0",
        "libsystemd.so.0",
        "libudev.so.1",
        "libselinux.so.1",
        "libmount.so.1",
        "libblkid.so.1",
        "libcap.so.2",
        "libcap-ng.so.0",
    }
)

EXCLUDED_GLOBS = (
    "ld-linux*.so*",
    "linux-vdso.so*",
    "libnsl.so*",
    "libnss_*.so*",
    "libGL*.so*",
    "libEGL*.so*",
    "libGLES*.so*",
    "libdrm_*.so*",
    "libva.so*",
    "libva-*.so*",
    "libvdpau*.so*",
    "libwayland-*.so*",
    "libwayland-client.so*",
    "libwayland-server.so*",
    "libwayland-egl.so*",
    "libwayland-cursor.so*",
    "libX11*.so*",
    "libxcb*.so*",
)


def fail(message: str) -> None:
    sys.exit(f"bundle_webkit: {message}")


def is_excluded(soname: str) -> bool:
    return soname in EXCLUDED_EXACT or any(
        fnmatch.fnmatchcase(soname, pattern) for pattern in EXCLUDED_GLOBS
    )


def is_elf(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with open(path, "rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def copy_file(src: Path, dst: Path, mode: int) -> None:
    real = src.resolve(strict=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    shutil.copy2(real, dst)
    os.chmod(dst, mode)


def ldd_deps(path: Path, env: dict[str, str] | None = None) -> tuple[dict[str, Path], list[str]]:
    proc = subprocess.run(["ldd", str(path)], capture_output=True, text=True, env=env, check=False)
    if proc.returncode != 0:
        fail(f"ldd failed on {path}: {proc.stderr.strip() or proc.stdout.strip()}")
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if "=>" not in line:
            continue
        lhs, rhs = line.split("=>", 1)
        soname = lhs.strip()
        rhs = rhs.strip()
        if rhs.startswith("not found"):
            missing.append(soname)
            continue
        target = rhs.split()[0]
        if target.startswith("/"):
            resolved[soname] = Path(target)
    return resolved, missing


def host_libdir() -> Path:
    for candidate in (
        Path("/usr/lib/x86_64-linux-gnu"),
        Path("/usr/lib64"),
        Path("/usr/lib"),
    ):
        if candidate.is_dir():
            return candidate
    fail("could not find the host library directory")


def find_webkit_host_paths(ndm_gui: Path) -> tuple[Path, Path, Path]:
    deps, missing = ldd_deps(ndm_gui)
    if missing:
        fail(f"ndm-gui has unresolved libraries: {', '.join(missing)}")
    webkit = deps.get("libwebkit2gtk-4.1.so.0")
    if webkit is None:
        fail("ndm-gui does not link libwebkit2gtk-4.1.so.0")
    webkit = webkit.resolve()
    data = webkit.read_bytes()
    candidates: list[Path] = []
    for match in re.finditer(rb"(?<=\x00)(/[A-Za-z0-9_./-]+/webkit2gtk-4\.1)(?=\x00)", data):
        candidates.append(Path(match.group(1).decode("utf-8")))
    libdir = host_libdir()
    candidates += [libdir / "webkit2gtk-4.1", Path("/usr/libexec/webkit2gtk-4.1")]
    exec_dir = next((path for path in candidates if (path / "WebKitWebProcess").is_file()), None)
    if exec_dir is None:
        fail(f"could not locate WebKitWebProcess (searched {[str(p) for p in candidates]})")
    bundle_dir = exec_dir / "injected-bundle"
    if not (bundle_dir / INJECTED_BUNDLE).is_file():
        for alt in (
            webkit.parent / "webkit2gtk-4.1/injected-bundle",
            Path("/usr/lib64/webkit2gtk-4.1/injected-bundle"),
        ):
            if (alt / INJECTED_BUNDLE).is_file():
                bundle_dir = alt
                break
        else:
            fail("could not locate libwebkit2gtkinjectedbundle.so")
    return webkit, exec_dir, bundle_dir


def bundle_helpers(root: Path, exec_dir: Path, bundle_dir: Path) -> list[Path]:
    dst_exec = root / WEBKIT_REL
    dst_exec.mkdir(parents=True, exist_ok=True)
    seeds: list[Path] = []
    for name in WEBKIT_HELPERS_REQUIRED:
        src = exec_dir / name
        if not src.is_file():
            fail(f"missing required WebKit helper {src}")
        dst = dst_exec / name
        copy_file(src, dst, 0o755)
        seeds.append(dst)
    for name in WEBKIT_HELPERS_OPTIONAL:
        src = exec_dir / name
        if src.is_file():
            dst = dst_exec / name
            copy_file(src, dst, 0o755)
            seeds.append(dst)
    dst_bundle = root / INJECTED_REL / INJECTED_BUNDLE
    copy_file(bundle_dir / INJECTED_BUNDLE, dst_bundle, 0o644)
    seeds.append(dst_bundle)
    return seeds


def bundle_appindicator(root: Path, libdir: Path) -> list[Path]:
    """Tray icon library is dlopen'd by libappindicator-sys, so ldd never sees
    it. Bundle it (and its dependencies) explicitly."""
    dst_lib = root / "usr/lib"
    dst_lib.mkdir(parents=True, exist_ok=True)
    search_dirs = [libdir, Path("/usr/lib"), Path("/usr/lib64")]
    seeds: list[Path] = []
    ayatana = next(
        (d / "libayatana-appindicator3.so.1" for d in search_dirs if (d / "libayatana-appindicator3.so.1").is_file()),
        None,
    )
    legacy = next(
        (d / "libappindicator3.so.1" for d in search_dirs if (d / "libappindicator3.so.1").is_file()),
        None,
    )
    if ayatana is None and legacy is None:
        fail("could not find libayatana-appindicator3.so.1 or libappindicator3.so.1")
    if ayatana is not None:
        dst = dst_lib / "libayatana-appindicator3.so.1"
        copy_file(ayatana, dst, 0o644)
        seeds.append(dst)
        if legacy is None or legacy.resolve() == ayatana.resolve():
            link = dst_lib / "libappindicator3.so.1"
            if link.exists() or link.is_symlink():
                link.unlink()
            os.symlink("libayatana-appindicator3.so.1", link)
            legacy = None
    if legacy is not None:
        dst = dst_lib / "libappindicator3.so.1"
        copy_file(legacy, dst, 0o644)
        seeds.append(dst)
    return seeds


def bundle_gio_modules(root: Path, libdir: Path) -> list[Path]:
    src_dir = next(
        (
            path
            for path in (libdir / "gio/modules", Path("/usr/lib64/gio/modules"), Path("/usr/lib/gio/modules"))
            if path.is_dir()
        ),
        None,
    )
    if src_dir is None:
        fail("could not locate host gio/modules directory")
    dst_dir = root / "usr/lib/gio/modules"
    dst_dir.mkdir(parents=True, exist_ok=True)
    seeds: list[Path] = []
    for entry in sorted(src_dir.glob("*.so")):
        if entry.is_file():
            dst = dst_dir / entry.name
            copy_file(entry, dst, 0o644)
            seeds.append(dst)
    if not seeds:
        fail("no GIO modules found to bundle")
    tools = [
        shutil.which("gio-querymodules"),
        str(libdir / "glib-2.0/gio-querymodules"),
        "/usr/bin/gio-querymodules",
    ]
    tool = next((c for c in tools if c and Path(c).is_file()), None)
    if tool:
        subprocess.run([tool, str(dst_dir)], check=True)
    elif (src_dir / "giomodule.cache").is_file():
        copy_file(src_dir / "giomodule.cache", dst_dir / "giomodule.cache", 0o644)
    if not (dst_dir / "giomodule.cache").is_file():
        fail("could not generate gio/modules/giomodule.cache")
    return seeds


def bundle_gdk_pixbuf(root: Path, libdir: Path) -> list[Path]:
    base = next(
        (
            path
            for path in (
                libdir / "gdk-pixbuf-2.0/2.10.0",
                Path("/usr/lib64/gdk-pixbuf-2.0/2.10.0"),
                Path("/usr/lib/gdk-pixbuf-2.0/2.10.0"),
            )
            if (path / "loaders").is_dir()
        ),
        None,
    )
    if base is None:
        fail("could not locate host gdk-pixbuf loaders")
    dst_base = root / "usr/lib/gdk-pixbuf-2.0/2.10.0"
    dst_loaders = dst_base / "loaders"
    dst_loaders.mkdir(parents=True, exist_ok=True)
    seeds: list[Path] = []
    for entry in sorted((base / "loaders").glob("*.so")):
        if entry.is_file():
            dst = dst_loaders / entry.name
            copy_file(entry, dst, 0o644)
            seeds.append(dst)
    if not seeds:
        fail("no gdk-pixbuf loaders found to bundle")
    tools = [
        shutil.which("gdk-pixbuf-query-loaders"),
        str(libdir / "gdk-pixbuf-2.0/gdk-pixbuf-query-loaders"),
        "/usr/bin/gdk-pixbuf-query-loaders",
    ]
    tool = next((c for c in tools if c and Path(c).is_file()), None)
    cache_text = ""
    if tool:
        out = subprocess.run(
            [tool, *[str(p) for p in sorted((base / "loaders").glob("*.so"))]],
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode == 0:
            cache_text = out.stdout
    if not cache_text and (base / "loaders.cache").is_file():
        cache_text = (base / "loaders.cache").read_text(encoding="utf-8")
    if not cache_text:
        fail("could not generate gdk-pixbuf loaders.cache")
    cache_text = re.sub(r'"/[^"\n]+/loaders/([^"/\n]+\.so)"', r'"\1"', cache_text)
    (dst_base / "loaders.cache").write_text(cache_text, encoding="utf-8")
    os.chmod(dst_base / "loaders.cache", 0o644)
    return seeds


def bundle_typelibs(root: Path, libdir: Path) -> None:
    src_dir = next(
        (
            path
            for path in (
                libdir / "girepository-1.0",
                Path("/usr/lib64/girepository-1.0"),
                Path("/usr/lib/girepository-1.0"),
            )
            if path.is_dir()
        ),
        None,
    )
    if src_dir is None:
        fail("could not locate host girepository-1.0 typelibs")
    dst_dir = root / "usr/lib/girepository-1.0"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src_dir.glob("*.typelib")):
        if entry.is_file():
            copy_file(entry, dst_dir / entry.name, 0o644)
    for required in REQUIRED_TYPELIBS:
        if not (dst_dir / required).is_file():
            fail(f"missing required typelib {required} (install gir1.2-webkit2-4.1/gir1.2-gtk-3.0)")


def collect_shared_libs(root: Path, seeds: list[Path]) -> int:
    dst_lib = root / "usr/lib"
    dst_lib.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{dst_lib}" + (
        f":{env['LD_LIBRARY_PATH']}" if env.get("LD_LIBRARY_PATH") else ""
    )
    bundled = {p.name for p in dst_lib.iterdir() if p.is_file() or p.is_symlink()}
    queue: deque[Path] = deque(seeds)
    visited: set[Path] = set()
    copied = 0
    while queue:
        current = queue.popleft()
        if current in visited or not is_elf(current):
            continue
        visited.add(current)
        deps, missing = ldd_deps(current, env=env)
        if missing:
            fail(f"unresolved shared libraries in {current}: {', '.join(missing)}")
        for soname, host_path in deps.items():
            if is_excluded(soname) or soname in bundled:
                continue
            dst = dst_lib / soname
            copy_file(host_path, dst, 0o644)
            bundled.add(soname)
            copied += 1
            queue.append(dst)
    return copied


def patch_webkit_paths(root: Path, old_exec: bytes) -> int:
    new_exec = b"usr/lib/webkit2gtk-4.1"
    new_inj = b"usr/lib/webkit2gtk-4.1/injected-bundle/"
    old_inj = old_exec + b"/injected-bundle/"
    if len(new_exec) > len(old_exec) or len(new_inj) > len(old_inj):
        fail("relative WebKit helper path does not fit in the compiled-in path")
    fit_exec = new_exec + b"/" * (len(old_exec) - len(new_exec))
    fit_inj = new_inj + b"/" * (len(old_inj) - len(new_inj))
    patched = 0
    for path in sorted(root.rglob("*")):
        if not is_elf(path):
            continue
        data = bytearray(path.read_bytes())
        if old_exec not in data:
            continue
        data = bytearray(bytes(data).replace(old_inj, fit_inj).replace(old_exec, fit_exec))
        if old_exec in data:
            fail(f"WebKit helper path still present in {path} after patching")
        path.write_bytes(bytes(data))
        patched += 1
    if patched == 0:
        fail("did not find the WebKitGTK helper path to patch in any bundled ELF")
    return patched


def set_rpaths(root: Path) -> None:
    patchelf = shutil.which("patchelf")
    if not patchelf:
        fail("patchelf is required")

    def apply(path: Path, rpath: str) -> None:
        if not is_elf(path):
            return
        mode = path.stat().st_mode
        if not (mode & stat.S_IWUSR):
            os.chmod(path, mode | stat.S_IWUSR)
        subprocess.run([patchelf, "--set-rpath", rpath, str(path)], check=True)
        os.chmod(path, mode)

    for binary in ("ndm", "ndm-gui"):
        path = root / "usr/bin" / binary
        if path.is_file():
            apply(path, "$ORIGIN/../lib")
    for path in sorted((root / "usr/lib").glob("*.so*")):
        apply(path, "$ORIGIN")
    helper_dir = root / WEBKIT_REL
    for path in sorted(helper_dir.iterdir() if helper_dir.is_dir() else []):
        if path.is_file():
            apply(path, "$ORIGIN/..")
    injected_dir = root / INJECTED_REL
    for path in sorted(injected_dir.glob("*.so*") if injected_dir.is_dir() else []):
        apply(path, "$ORIGIN/../..")
    for path in sorted((root / "usr/lib/gio/modules").glob("*.so")):
        apply(path, "$ORIGIN/../..")
    for path in sorted((root / "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders").glob("*.so")):
        apply(path, "$ORIGIN/../../..")


def bundle(root: Path) -> None:
    ndm_gui = root / "usr/bin/ndm-gui"
    if not ndm_gui.is_file():
        fail(f"missing {ndm_gui}")
    webkit, exec_dir, bundle_dir = find_webkit_host_paths(ndm_gui)
    libdir = host_libdir()
    old_exec = str(exec_dir).encode("utf-8")
    seeds: list[Path] = [ndm_gui]
    ndm_cli = root / "usr/bin/ndm"
    if ndm_cli.is_file():
        seeds.append(ndm_cli)
    seeds += bundle_helpers(root, exec_dir, bundle_dir)
    seeds += bundle_appindicator(root, libdir)
    seeds += bundle_gio_modules(root, libdir)
    seeds += bundle_gdk_pixbuf(root, libdir)
    bundle_typelibs(root, libdir)
    copied = collect_shared_libs(root, seeds)
    for required in REQUIRED_WEBKIT_LIBS:
        if not (root / "usr/lib" / required).is_file():
            fail(f"required library {required} was not bundled")
    patched = patch_webkit_paths(root, old_exec)
    set_rpaths(root)
    verify(root)
    print(
        f"bundle_webkit: bundled {copied} libraries, {patched} ELF path patch(es), "
        f"WebKitGTK from {webkit}"
    )


def glibc_max(path: Path) -> tuple[int, ...]:
    out = subprocess.run(["readelf", "-V", str(path)], capture_output=True, text=True, check=False)
    versions = re.findall(r"GLIBC_(\d+)\.(\d+)(?:\.(\d+))?", out.stdout)
    if not versions:
        return (0,)
    return max(tuple(int(part) for part in version if part) for version in versions)


def has_v3_isa(path: Path) -> bool:
    out = subprocess.run(["readelf", "-n", str(path)], capture_output=True, text=True, check=False)
    return "x86-64-v3" in out.stdout.lower()


def verify(root: Path) -> None:
    root = root.resolve()
    usr_lib = root / "usr/lib"
    ndm_gui = root / "usr/bin/ndm-gui"
    if not ndm_gui.is_file():
        fail(f"missing {ndm_gui}")
    helpers = [root / WEBKIT_REL / name for name in WEBKIT_HELPERS_REQUIRED]
    for helper in helpers:
        if not helper.is_file():
            fail(f"missing WebKit helper {helper}")
    injected = root / INJECTED_REL / INJECTED_BUNDLE
    if not injected.is_file():
        fail(f"missing injected bundle {injected}")
    for required in REQUIRED_WEBKIT_LIBS:
        if not (usr_lib / required).is_file():
            fail(f"missing bundled library {required}")
    for typelib in REQUIRED_TYPELIBS:
        if not (root / "usr/lib/girepository-1.0" / typelib).is_file():
            fail(f"missing bundled typelib {typelib}")
    if not (root / "usr/lib/gio/modules/giomodule.cache").is_file():
        fail("missing gio/modules/giomodule.cache")
    if not (root / "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache").is_file():
        fail("missing gdk-pixbuf loaders.cache")

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = str(usr_lib) + (
        f":{env['LD_LIBRARY_PATH']}" if env.get("LD_LIBRARY_PATH") else ""
    )
    appindicator = usr_lib / "libayatana-appindicator3.so.1"
    if not appindicator.is_file():
        appindicator = usr_lib / "libappindicator3.so.1"
    if not appindicator.exists():
        fail("missing bundled tray library libayatana-appindicator3.so.1 / libappindicator3.so.1")
    targets = [ndm_gui, *helpers, injected, appindicator]
    targets += sorted((root / "usr/lib/gio/modules").glob("*.so"))
    targets += sorted((root / "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders").glob("*.so"))
    for target in targets:
        deps, missing = ldd_deps(target, env=env)
        if missing:
            fail(f"{target}: missing shared libraries: {', '.join(missing)}")
        for soname, resolved in deps.items():
            if is_excluded(soname):
                continue
            if not resolved.resolve().is_relative_to(usr_lib):
                fail(f"{target}: {soname} resolved outside the bundle: {resolved}")
    deps, _ = ldd_deps(ndm_gui, env=env)
    for soname in ("libwebkit2gtk-4.1.so.0", "libjavascriptcoregtk-4.1.so.0", "libgtk-3.so.0"):
        resolved = deps.get(soname)
        if resolved is None or not resolved.resolve().is_relative_to(usr_lib):
            fail(f"ndm-gui resolved {soname} outside the bundle: {resolved}")
        print(f"ldd: {soname} => {resolved.resolve()}")

    # The compiled-in helper path must be the relative package path, not /usr.
    webkit_data = (usr_lib / "libwebkit2gtk-4.1.so.0").read_bytes()
    if b"usr/lib/webkit2gtk-4.1" not in webkit_data:
        fail("libwebkit2gtk has no relative helper path")
    if b"/usr/lib/x86_64-linux-gnu/webkit2gtk-4.1" in webkit_data:
        fail("libwebkit2gtk still contains the system helper path")

    # GLIBC <= 2.35 and no x86-64-v3 for ndm, ndm-gui and every bundled ELF.
    max_found = (0,)
    for path in sorted(root.rglob("*")):
        if not is_elf(path):
            continue
        if has_v3_isa(path):
            fail(f"{path} requires x86-64-v3")
        top = glibc_max(path)
        if top > MAX_GLIBC:
            fail(f"{path} requires GLIBC_{'.'.join(str(v) for v in top)} (> 2.35)")
        if top > max_found:
            max_found = top
    print(f"gates: max GLIBC_{'.'.join(str(v) for v in max_found)}, no x86-64-v3 in bundled ELFs")
    print(f"verify: OK ({root})")


def main(argv: list[str]) -> None:
    if len(argv) != 3 or argv[1] not in ("bundle", "verify"):
        fail("usage: bundle_webkit.py bundle|verify <root>")
    root = Path(argv[2])
    if argv[1] == "bundle":
        bundle(root)
    else:
        verify(root)


if __name__ == "__main__":
    main(sys.argv)
