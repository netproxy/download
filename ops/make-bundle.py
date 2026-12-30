#!/usr/bin/env python3
"""Build / verify ops-bundle.tar.gz + the BUNDLE_SHA256 pinned in install.sh.

The bundle is the single-download package install.sh fetches first
(per-file download stays as fallback). It contains exactly the FILES +
OPTIONAL_FILES lists parsed out of install.sh, so the file list has one
source of truth.

Usage:
  python3 ops/make-bundle.py           # regenerate bundle, pin sha256 in install.sh
  python3 ops/make-bundle.py --check   # CI: fail if bundle or pinned sha drifted

The tar.gz is deterministic (sorted entries, mtime/uid/gid zeroed,
gzip header mtime 0), so --check can byte-compare a fresh build against
the committed bundle on any machine.
"""
import gzip
import hashlib
import io
import os
import re
import sys
import tarfile

OPS = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.join(OPS, "install.sh")
BUNDLE = os.path.join(OPS, "ops-bundle.tar.gz")


def parse_list(text, name):
    m = re.search(rf'^{name}="([^"]*)"', text, re.M)
    if not m:
        raise SystemExit(f"make-bundle: {name} list not found in install.sh")
    return m.group(1).split()


def build_bundle(files):
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for rel in sorted(files):
            data = open(os.path.join(OPS, rel), "rb").read()
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if rel == "pushnova-ops" else 0o644
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
        gz.write(tar_buf.getvalue())
    return out.getvalue()


def main():
    check = "--check" in sys.argv[1:]
    text = open(INSTALL, encoding="utf-8").read()
    files = parse_list(text, "FILES") + parse_list(text, "OPTIONAL_FILES")
    bundle = build_bundle(files)
    sha = hashlib.sha256(bundle).hexdigest()

    if check:
        ok = True
        if not os.path.exists(BUNDLE):
            print("make-bundle --check: ops-bundle.tar.gz missing; run python3 ops/make-bundle.py")
            ok = False
        elif open(BUNDLE, "rb").read() != bundle:
            print("make-bundle --check: ops-bundle.tar.gz drifted from ops sources; run python3 ops/make-bundle.py")
            ok = False
        m = re.search(r'^BUNDLE_SHA256="([0-9a-f]{64})"', text, re.M)
        if not m:
            print("make-bundle --check: BUNDLE_SHA256 not pinned in install.sh")
            ok = False
        elif m.group(1) != sha:
            print(f"make-bundle --check: install.sh BUNDLE_SHA256={m.group(1)} != bundle {sha}")
            ok = False
        if not ok:
            raise SystemExit(1)
        print(f"make-bundle --check: OK ({len(files)} files, {len(bundle)} bytes, sha256 {sha[:12]}...)")
        return

    open(BUNDLE, "wb").write(bundle)
    if re.search(r'^BUNDLE_SHA256="[^"]*"', text, re.M):
        text = re.sub(r'^BUNDLE_SHA256="[^"]*"', f'BUNDLE_SHA256="{sha}"', text, count=1, flags=re.M)
    else:
        raise SystemExit("make-bundle: BUNDLE_SHA256 line not found in install.sh")
    open(INSTALL, "w", encoding="utf-8").write(text)
    print(f"wrote {BUNDLE}: {len(files)} files, {len(bundle)} bytes, sha256 {sha}")


if __name__ == "__main__":
    main()
