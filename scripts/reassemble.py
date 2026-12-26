from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

PART_RE = re.compile(r"^(?P<base>.+)\.(?P<index>\d{3})\.part$")


class ReassembleError(Exception):
    pass


def find_parts(source: Path) -> list[Path]:
    parts = []
    for entry in sorted(source.iterdir()):
        match = PART_RE.match(entry.name)
        if entry.is_file() and match:
            parts.append(entry)
    if not parts:
        raise ReassembleError("no .part files were found")
    bases = {PART_RE.match(part.name).group("base") for part in parts}  # type: ignore[union-attr]
    if len(bases) != 1:
        raise ReassembleError("multiple split archives were found; put one archive's parts in a folder")
    base = next(iter(bases))
    ordered: list[Path] = []
    for expected, part in enumerate(parts):
        index = int(PART_RE.match(part.name).group("index"))  # type: ignore[union-attr]
        if index != expected:
            raise ReassembleError(f"missing part {expected:03d} for {base}")
        ordered.append(part)
    return ordered


def reassemble(source: Path, output: Path, *, sha256: str | None = None) -> tuple[Path, int, str]:
    parts = find_parts(source)
    name = PART_RE.match(parts[0].name).group("base")  # type: ignore[union-attr]
    target = output / name if output.is_dir() else output
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with target.open("wb") as sink:
        for part in parts:
            with part.open("rb") as chunk:
                while True:
                    block = chunk.read(1024 * 1024)
                    if not block:
                        break
                    sink.write(block)
                    digest.update(block)
                    size += len(block)
    actual = digest.hexdigest()
    if sha256 and actual.lower() != sha256.strip().lower():
        raise ReassembleError(f"sha256 mismatch: expected {sha256}, got {actual}")
    return target, size, actual


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Join Bale split-archive parts (zipname.000.part, zipname.001.part, ...) back into one file"
    )
    parser.add_argument("source", help="folder containing the downloaded .part files")
    parser.add_argument("output", help="output file path or an existing destination folder")
    parser.add_argument("--sha256", default=None, help="optional expected SHA-256 to verify the joined file")
    args = parser.parse_args(argv)
    try:
        target, size, actual = reassemble(Path(args.source), Path(args.output), sha256=args.sha256)
    except (ReassembleError, OSError) as exc:
        print(f"reassemble failed: {exc}", file=sys.stderr)
        return 1
    print(f"joined {target} ({size} bytes)")
    print(f"sha256: {actual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
