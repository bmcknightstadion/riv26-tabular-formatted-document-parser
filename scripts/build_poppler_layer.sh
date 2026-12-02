#!/bin/bash
# Builds layers/poppler (pdftoppm, pdfinfo and their shared libraries) for the
# Lambda python3.13 x86_64 runtime (Amazon Linux 2023). The layer is mounted at /opt,
# so binaries land in /opt/bin and libraries in /opt/lib, which Lambda puts on
# PATH and LD_LIBRARY_PATH.
#
# Works on an Amazon Linux 2023 host (uses dnf directly). On any other host it
# needs Docker and runs the same steps inside amazonlinux:2023.
set -euo pipefail

cd "$(dirname "$0")/.."
OUT="layers/poppler"

build() {
    local work="$1" out="$2"
    local root="${work}/root"
    rm -rf "${work}" "${out}"
    mkdir -p "${root}" "${work}/cache" "${work}/log" "${out}/bin" "${out}/lib" "${out}/etc"
    dnf install -y --installroot="${root}" --releasever=latest \
        --setopt=cachedir="${work}/cache" --setopt=logdir="${work}/log" \
        --setopt=persistdir="${work}/persist" --setopt=install_weak_deps=False \
        --setopt=tsflags=nodocs poppler-utils >"${work}/dnf.log" 2>&1 \
        || { tail -20 "${work}/dnf.log"; exit 1; }
    ROOT="${root}" OUT="${out}" python3 - <<'PY'
import os, shutil, subprocess
root, out = os.environ["ROOT"], os.environ["OUT"]
# Provided by the Lambda runtime itself.
skip = {"libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1",
        "ld-linux-x86-64.so.2", "libutil.so.1", "libresolv.so.2", "libgcc_s.so.1",
        "libstdc++.so.6"}
libdirs = [root + "/usr/lib64", root + "/lib64", root + "/usr/lib"]

def find(name):
    for d in libdirs:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return os.path.realpath(p)

def needed(path):
    text = subprocess.check_output(["readelf", "-d", path], text=True)
    return [l.split("[")[1].split("]")[0] for l in text.splitlines() if "NEEDED" in l]

todo, seen = [], {}
for tool in ("pdftoppm", "pdfinfo"):
    src = f"{root}/usr/bin/{tool}"
    shutil.copy2(src, f"{out}/bin/{tool}")
    todo += needed(src)
while todo:
    name = todo.pop()
    if name in seen or name in skip:
        continue
    path = find(name)
    if not path:
        raise SystemExit(f"unresolved library: {name}")
    seen[name] = path
    todo += needed(path)
for name, path in seen.items():
    shutil.copy2(path, f"{out}/lib/{name}")
if os.path.isdir(root + "/etc/fonts"):
    shutil.copytree(root + "/etc/fonts", out + "/etc/fonts", dirs_exist_ok=True)
print(f"poppler layer: {len(seen)} libraries")
PY
}

if command -v dnf >/dev/null 2>&1 && grep -q 'Amazon Linux' /etc/os-release 2>/dev/null; then
    build "$(mktemp -d)" "${OUT}"
else
    command -v docker >/dev/null 2>&1 || { echo "Need an Amazon Linux 2023 host or Docker" >&2; exit 1; }
    rm -rf "${OUT}"
    docker run --rm -v "$PWD":/work -w /work amazonlinux:2023 bash -c \
        'dnf install -y -q python3 binutils >/dev/null && bash -c "source <(sed -n \"/^build()/,/^}/p\" scripts/build_poppler_layer.sh); build /tmp/w layers/poppler"'
fi
du -sh "${OUT}"
