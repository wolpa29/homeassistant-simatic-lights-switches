# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Build two local test packages. No Home Assistant instance is contacted."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "simatic"


def build(dest: Path, observe: bool) -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    version = manifest["version"]
    label = "READ-ONLY" if observe else "CONTROL"
    dest.mkdir(parents=True, exist_ok=True)
    file = dest / f"PLC-Control-for-S7-{version}-{label}.zip"
    with ZipFile(file, "w") as archive:
        for path in sorted(COMPONENT.rglob("*")):
            if (
                path.name != "LICENSE"
                and path.suffix not in {".json", ".png", ".py", ".yaml"}
            ) or not path.is_file():
                continue
            data = path.read_bytes()
            if observe and path.name == "const.py":
                flag = b"FORCE_READ_ONLY = False"
                if data.count(flag) != 1:
                    raise RuntimeError("Cannot enforce read-only mode")
                data = data.replace(flag, b"FORCE_READ_ONLY = True")
            if observe and path.name == "manifest.json":
                manifest["name"] += " (READ ONLY)"
                data = (json.dumps(manifest, indent=2) + "\n").encode()
            info = ZipInfo(path.relative_to(ROOT).as_posix())
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED)
    with ZipFile(file) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("Zip integrity check failed")
        if (
            archive.read("custom_components/simatic/LICENSE")
            != (ROOT / "LICENSE").read_bytes()
        ):
            raise RuntimeError("Package license does not match the repository")
        flag = f"FORCE_READ_ONLY = {observe}".encode()
        if flag not in archive.read("custom_components/simatic/const.py"):
            raise RuntimeError("Incorrect write policy")
    print(file.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    for read_only in (True, False):
        build(args.destination, read_only)
