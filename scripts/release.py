import argparse
import json
import re
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from zipfile import ZipFile

PACKAGES = {"fastapi-reloader", "hmr-daemon", "mcp-hmr", "uvicorn-hmr"}
VERSION = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"


def release_target(tag: str) -> tuple[str, str]:
    match = re.fullmatch(rf"([a-z0-9-]+)/v({VERSION})", tag)
    if not match or match[1] not in PACKAGES:
        raise ValueError(f"Unsupported release tag: {tag!r}")
    return match[1], match[2]


def verify_metadata(archive: ZipFile, package: str, version: str):
    entries = [name for name in archive.namelist() if name.count("/") == 1 and name.endswith(".dist-info/METADATA")]
    if len(entries) != 1:
        raise ValueError("Expected one wheel METADATA entry")
    metadata = BytesParser(policy=default).parsebytes(archive.read(entries[0]), headersonly=True)
    names = metadata.get_all("Name", [])
    versions = metadata.get_all("Version", [])
    if len(names) != 1 or re.sub(r"[-_.]+", "-", names[0]).lower() != package or versions != [version]:
        raise ValueError(f"Wheel metadata does not match release {package}/v{version}: Name={names!r}, Version={versions!r}")


def verified_wheel(dist: Path, package: str, version: str) -> Path:
    wheels = list(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"Expected exactly one wheel, found {len(wheels)}")
    with ZipFile(wheels[0]) as archive:
        verify_metadata(archive, package, version)
    return wheels[0]


def publish(tag: str, package: str):
    target, version = release_target(tag)
    if target != package:
        raise ValueError(f"Release tag selects {target}, not {package}")
    with TemporaryDirectory() as directory:
        run(["uv", "build", f"packages/{package}", "--wheel", "--out-dir", directory], check=True)
        wheel = verified_wheel(Path(directory), package, version)
        run(["uv", "publish", str(wheel)], check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["target", "publish"])
    parser.add_argument("tag")
    parser.add_argument("package", nargs="?")
    args = parser.parse_args()
    if args.command == "target" and args.package is None:
        package, _ = release_target(args.tag)
        print(f"packages={json.dumps([package])}")
    elif args.command == "publish" and args.package is not None:
        publish(args.tag, args.package)
    else:
        parser.error("target takes a tag; publish also requires the selected package")


if __name__ == "__main__":
    main()
