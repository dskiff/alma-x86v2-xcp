#!/usr/bin/env python3
"""Write a release's release.json: what it published, and what it was built from.

Usage: release-json.py --tag TAG --commit SHA --run-url URL --reasons FILE
                       [--prerelease] [--base TAG --base-assets DIR]
                       [--classification FILE] ASSETS_DIR > release.json

ASSETS_DIR holds this release's <image>-<AlmaLinux version>-<tag>.SHA256SUMS,
.content-digest and .evidence.tar.gz assets (see release.yml); each evidence
tarball has the build's runner.txt. --base-assets holds the base release's
.SHA256SUMS and .content-digest, so each image says whether it changed since
the base. The commits since the base come from git, so this runs in a
checkout that has both (fetch-depth: 0). --base and --base-assets go
together; only the first release has no base.

--classification is the output of `scripts/release-inputs.py classify BASE
COMMIT` (step 1's classifier over release/inputs.toml): a JSON object whose
"images" holds, per image, the input classes that changed since the base, with
their paths, and the rule a change to that image's .vhd falls under. Each
image's object is copied whole. Without the file, or for an image it doesn't
name, classification is null.

The output is the machine-readable record of the release, for the release
check to read its baseline from instead of parsing the notes:

{
  "schema": 1,
  "tag": "v0.20261207.0", "commit": "<sha>", "prerelease": false,
  "base": "v0.20261203.0" or null, "run_url": "...", "reasons": ["..."],
  "commits": [{"sha": "<sha>", "subject": "..."}],   # base..commit, oldest first; null without a base
  "images": {
    "alma9": {
      "almalinux": "9.7",
      "vhd": {"name": "alma9-9.7-<tag>.vhd", "sha256": "..."},
      "vhd_zst": {"name": "alma9-9.7-<tag>.vhd.zst", "sha256": "..."},
      "content_digest": "...",
      "source_date_epoch": 1764000000,
      "base": {"vhd_sha256": "...", "content_digest": "..."} or null,
      "changed": {"vhd": true, "content": false} or null,
      "classification": {"rule": "release", "classes": {...}, ...} or null,
      "runner": {"image_os": "ubuntu26", ...}   # scripts/repro/runner-info.sh
    }
  }
}

Bump "schema" on any change a reader has to know about; adding a key isn't one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile

SHA256 = re.compile(r"^[0-9a-f]{64}$")


def fail(msg: str) -> None:
    print(f"release-json: {msg}", file=sys.stderr)
    sys.exit(1)


def read_sums(path: str) -> dict[str, str]:
    """A SHA256SUMS file as {file name: digest}."""
    sums = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            digest, _, name = line.rstrip("\n").partition("  ")
            if not SHA256.match(digest) or not name:
                fail(f"{path}: bad line {line!r}")
            sums[name] = digest
    return sums


def read_digest(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        digest = f.read().strip()
    if not SHA256.match(digest):
        fail(f"{path} doesn't hold a SHA-256 digest")
    return digest


def parse_runner(text: str) -> dict[str, str]:
    """runner-info.sh's "key: value" lines as a dict, in order."""
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            info[key] = value
    return info


def from_evidence(path: str) -> tuple[dict[str, str], int | None]:
    """The runner info and source_date_epoch in an evidence tarball (None for an epoch it lacks)."""
    runner = epoch = None
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.removeprefix("./")
            if name == "runner.txt" and member.isfile():
                runner = parse_runner(tar.extractfile(member).read().decode())
            elif name == "build-evidence/source_date_epoch" and member.isfile():
                value = tar.extractfile(member).read().decode().strip()
                if value.isdigit():
                    epoch = int(value)
    if runner is None:
        fail(f"{path} has no runner.txt")
    return runner, epoch


def assets_by_image(directory: str, tag: str) -> dict[str, dict[str, str]]:
    """{image: {"version": ..., "sums": path, "digest": path, "evidence": path}} for one release's assets."""
    pattern = re.compile(
        r"^(alma[0-9]+)-([0-9]+\.[0-9]+)-" + re.escape(tag) + r"\.(SHA256SUMS|content-digest|evidence\.tar\.gz)$"
    )
    kinds = {"SHA256SUMS": "sums", "content-digest": "digest", "evidence.tar.gz": "evidence"}
    images: dict[str, dict[str, str]] = {}
    for name in sorted(os.listdir(directory)):
        m = pattern.match(name)
        if not m:
            continue
        image, version, kind = m.groups()
        entry = images.setdefault(image, {"version": version})
        if entry["version"] != version:
            fail(f"{image} has assets for both AlmaLinux {entry['version']} and {version}")
        entry[kinds[kind]] = os.path.join(directory, name)
    return images


def commits(base: str, commit: str) -> list[dict[str, str]]:
    out = subprocess.run(
        ["git", "log", "--reverse", "--format=%H%x00%s", f"{base}..{commit}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    result = []
    for line in out.splitlines():
        sha, _, subject = line.partition("\0")
        result.append({"sha": sha, "subject": subject})
    return result


def image_record(
    image: str, files: dict[str, str], tag: str, base_files: dict[str, str] | None, classification: object
) -> dict[str, object]:
    for kind in ("sums", "digest", "evidence"):
        if kind not in files:
            fail(f"{image} has no {kind} asset")
    stem = f"{image}-{files['version']}-{tag}"
    sums = read_sums(files["sums"])
    for name in (f"{stem}.vhd", f"{stem}.vhd.zst"):
        if name not in sums:
            fail(f"{files['sums']} has no digest for {name}")
    content_digest = read_digest(files["digest"])
    runner, epoch = from_evidence(files["evidence"])

    base = changed = None
    if base_files is not None:
        for kind in ("sums", "digest"):
            if kind not in base_files:
                fail(f"the base release has no {kind} asset for {image}")
        base_sums = read_sums(base_files["sums"])
        base_vhd = [d for n, d in base_sums.items() if n.endswith(".vhd")]
        if len(base_vhd) != 1:
            fail(f"{base_files['sums']} doesn't have exactly one .vhd digest")
        base = {"vhd_sha256": base_vhd[0], "content_digest": read_digest(base_files["digest"])}
        changed = {
            "vhd": base["vhd_sha256"] != sums[f"{stem}.vhd"],
            "content": base["content_digest"] != content_digest,
        }

    return {
        "almalinux": files["version"],
        "vhd": {"name": f"{stem}.vhd", "sha256": sums[f"{stem}.vhd"]},
        "vhd_zst": {"name": f"{stem}.vhd.zst", "sha256": sums[f"{stem}.vhd.zst"]},
        "content_digest": content_digest,
        "source_date_epoch": epoch,
        "base": base,
        "changed": changed,
        "classification": classification,
        "runner": runner,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--tag", required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--base", default="")
    p.add_argument("--prerelease", action="store_true")
    p.add_argument("--run-url", required=True)
    p.add_argument("--reasons", required=True, help="file with one reason per line")
    p.add_argument("--classification", help="output of scripts/release-inputs.py classify")
    p.add_argument("--base-assets", help="directory with the base release's .SHA256SUMS and .content-digest")
    p.add_argument("assets", help="directory with this release's assets")
    args = p.parse_args()

    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        fail(f"--commit {args.commit!r} isn't a full commit SHA")

    # Assets are named by the version: the tag, less the pre/ that a
    # pre-release's tag starts with.
    version = args.tag.removeprefix("pre/")
    images = assets_by_image(args.assets, version)
    if not images:
        fail(f"no assets for {version} in {args.assets}")

    if bool(args.base) != bool(args.base_assets):
        fail("--base and --base-assets go together")
    base_images: dict[str, dict[str, str]] = {}
    if args.base:
        base_images = assets_by_image(args.base_assets, args.base)

    classification: dict[str, object] = {}
    if args.classification:
        with open(args.classification, encoding="utf-8") as f:
            classification = json.load(f).get("images")
        if not isinstance(classification, dict):
            fail(f"{args.classification} has no images object")

    with open(args.reasons, encoding="utf-8") as f:
        reasons = [line.strip() for line in f if line.strip()]

    # Images in AlmaLinux version order: alma9 before alma10.
    order = sorted(images, key=lambda i: int(i.removeprefix("alma")))
    record = {
        "schema": 1,
        "tag": args.tag,
        "commit": args.commit,
        "prerelease": args.prerelease,
        "base": args.base or None,
        "run_url": args.run_url,
        "reasons": reasons,
        "commits": commits(args.base, args.commit) if args.base else None,
        "images": {i: image_record(i, images[i], version, base_images.get(i), classification.get(i)) for i in order},
    }
    json.dump(record, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
