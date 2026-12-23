#!/usr/bin/env python3
"""Build independently installable skills from explicit file lists."""

import argparse
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
# Keep personal settings, backups, work files and tests out of release archives.
FILES = {
    "maxkb-agents": ("scripts/main.py",),
    "maxkb-knowledge-maintenance": (
        "scripts/maxkb_knowledge.py",
        "scripts/client.py",
        "scripts/adapters/__init__.py",
        "scripts/adapters/v2.py",
        "scripts/adapters/v3.py",
        "references/api.md",
    ),
}


def package(source: Path, output: Path) -> Path:
    name = source.name
    target = output / (name + ".zip")
    members = ("SKILL.md", ".env.example", *FILES[name])
    output.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output, suffix=".tmp", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with ZipFile(path, "w") as archive:
            for member in members:
                file = source / member
                if file.resolve() != file.absolute():
                    raise ValueError(f"Refusing to package a symlink: {member}")
                info = ZipInfo(f"{name}/{member}")
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, file.read_bytes(), compress_type=ZIP_DEFLATED)
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("skill", nargs="?", choices=sorted(FILES), help="Omit to package both skills")
    args = parser.parse_args()
    for name in [args.skill] if args.skill else FILES:
        print(package(ROOT / "skills" / name, args.output_dir))


if __name__ == "__main__":
    main()
