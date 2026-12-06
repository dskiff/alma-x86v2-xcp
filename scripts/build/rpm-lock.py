#!/usr/bin/env python3
"""Lock and fetch the exact RPMs an image is built from.

  rpm-lock.py lock <image> <packages.txt>...
      Resolve every package an unlocked build installed against
      rpms/<image>.repos, and write rpms/<image>.lock: each repository's
      metadata revision and comps file and each RPM's path and SHA-256. The
      build evidence lists those packages (`rpm -qa`) in two files:
      packages.txt, the image's, and build-only-packages.txt, those the build
      installed for itself and removed again (scripts/guest/remove-scan-tools.sh).
      Give both: the lockfile holds every package the build installs.

  rpm-lock.py check <image> <packages.txt>...
      Check that a locked build installed exactly the packages
      rpms/<image>.lock lists, in the same files as lock: none missing, none
      other, whatever installed them (Anaconda, or a CIS remediation's dnf).
      scripts/build/finalize.sh runs it on every locked build.

  rpm-lock.py fetch <image> <dir>
      Download what rpms/<image>.lock lists, check each file's SHA-256, and
      make <dir> a repository of exactly those packages (createrepo_c), which
      the installer then installs from and nothing else. Downloads are cached
      in $RPM_CACHE (default ~/.cache/alma-x86v2-xcp/rpms), by digest.
      Refuses a stale lockfile (see `sealed`), unless RPM_LOCK_ALLOW_STALE=1,
      and, like check, one whose repositories aren't rpms/<image>.repos'.

  rpm-lock.py sealed <image>...
      Check that each rpms/<image>.lock is exactly what `lock` wrote: its
      last line, the seal, is the SHA-256 of the rest of the file. Exits 1
      when a lockfile is stale: edited since, as when Renovate bumps a
      repository's revision (the rpm lines are still the old resolution, and
      RPM lock will rewrite the file), or with no seal at all. A missing
      lockfile (a new image's, before RPM lock writes its first) fails the
      same way.

  rpm-lock.py validate <lockfile> <repos>
      Check a lockfile from somewhere else, before anything uses it: what
      every locked build checks (at most 2 MiB of printable ASCII lines,
      each a comment or a well-formed repo, comps or rpm line, and its repo
      lines exactly the repositories in <repos>, in order), and sealed.
      .github/workflows/rpm-lock-push.yml runs it on each lockfile an RPM
      lock run uploaded, against the branch's rpms/<image>.repos, before
      committing it.

A locked build installs the same packages whatever the upstream repositories
hold by then. Renovate notices when a repository's metadata changes (the
revision in each `repo` line); .github/workflows/rpm-lock.yml then rewrites the
lockfile from an unlocked build. Until then the lockfile is stale, and the
seal says so, so that no build is spent on it (the Reproducibility workflow
fails such a head at once, and RPM lock's commit replaces it).
"""

import concurrent.futures
import gzip
import hashlib
import io
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_NS = {"repo": "http://linux.duke.edu/metadata/repo"}
COMMON_NS = {"c": "http://linux.duke.edu/metadata/common"}
USER_AGENT = "alma-x86v2-xcp-rpm-lock"
# The last line of a lockfile `lock` wrote: the SHA-256 of every line above.
SEAL = re.compile(r"# Seal: ([0-9a-f]{64})\n")
# A lockfile's lines (parse_lock). Strict, since a lockfile may come from
# anyone who can push to a branch: printable ASCII split at \n only, so that
# what a diff shows as a comment can't hold a line; a repository is an https
# URL; a path is relative to it, and parse_lock() refuses an empty, . or ..
# segment, so that a path can only point into its repository. Which
# repositories, read_lock() and validate() hold to rpms/<image>.repos.
NAME = r"[a-z0-9][a-z0-9_-]*"
URL = r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~+-]+)*/"
PATH = r"[A-Za-z0-9._+~^/-]+"
SHA256 = r"[0-9a-f]{64}"
LINES = {
    "repo": re.compile(rf"repo ({NAME}) ({URL}) ([0-9]+)"),
    "comps": re.compile(rf"comps ({NAME}) ({PATH}) ({SHA256})"),
    "rpm": re.compile(rf"rpm ({NAME}) ({PATH}\.rpm) ({SHA256}) ([0-9]+)"),
}
MAX_LOCK = 2 * 1024 * 1024


def die(msg):
    print(f"rpm-lock: {msg}", file=sys.stderr)
    sys.exit(1)


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 3:
                raise RuntimeError(f"GET {url}: {e}") from e
        except OSError as e:
            if attempt == 3:
                raise RuntimeError(f"GET {url}: {e}") from e
        time.sleep(2**attempt)


def decompress(data):
    """Metadata as served: gzip, xz, zstd or plain, whatever its name says
    (some repositories' comps file is compressed under an .xml name)."""
    if data.startswith(b"\x1f\x8b"):
        return gzip.decompress(data)
    if data.startswith(b"\xfd7zXZ\x00"):
        return lzma.decompress(data)
    if data.startswith(b"\x28\xb5\x2f\xfd"):
        return subprocess.run(["zstd", "-dc"], input=data, stdout=subprocess.PIPE, check=True).stdout
    return data


def read_repos(image):
    return read_repos_file(os.path.join(ROOT, "rpms", f"{image}.repos"))


def read_repos_file(path):
    repos = []
    with open(path) as f:
        for n, raw_line in enumerate(f, 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split()
            if len(fields) != 2:
                die(f"{path}:{n}: not <name> <url>: {line!r}")
            name, url = fields
            repos.append((name, url if url.endswith("/") else url + "/"))
    if not repos:
        die(f"{path} lists no repositories")
    return repos


def repomd(url):
    """The revision, and the primary and comps locations, of a repository."""
    root = ET.fromstring(get(url + "repodata/repomd.xml"))
    revision = root.findtext("repo:revision", namespaces=REPO_NS)
    data = {}
    for d in root.findall("repo:data", REPO_NS):
        loc = d.find("repo:location", REPO_NS).get("href")
        checksum = d.find("repo:checksum", REPO_NS)
        data[d.get("type")] = (loc, checksum.get("type"), checksum.text)
    return revision, data


def check(data, kind, expected, what):
    actual = hashlib.new(kind, data).hexdigest()
    if actual != expected:
        raise RuntimeError(f"{what}: {kind} is {actual}, expected {expected}")


def primary(url, data):
    """Map 'name-version-release.arch' to (location, sha256, size)."""
    loc, kind, digest = data["primary"]
    raw = get(url + loc)
    check(raw, kind, digest, url + loc)
    packages = {}
    for _, elem in ET.iterparse(io.BytesIO(decompress(raw))):
        if elem.tag != f"{{{COMMON_NS['c']}}}package":
            continue
        name = elem.findtext("c:name", namespaces=COMMON_NS)
        arch = elem.findtext("c:arch", namespaces=COMMON_NS)
        ver = elem.find("c:version", COMMON_NS)
        checksum = elem.find("c:checksum", COMMON_NS)
        href = elem.find("c:location", COMMON_NS).get("href")
        size = elem.find("c:size", COMMON_NS).get("package")
        if checksum.get("type") != "sha256":
            raise RuntimeError(f"{url}: {name} has a {checksum.get('type')} checksum, not sha256")
        nvra = f"{name}-{ver.get('ver')}-{ver.get('rel')}.{arch}"
        packages.setdefault(nvra, (href, checksum.text, size))
        elem.clear()
    return packages


def installed(paths):
    """The packages in `rpm -qa` listings, as 'name-version-release.arch'.

    The listings are of different packages (the image's, and those the build
    removed), so a package in more than one is an error."""
    seen = {}
    for path in paths:
        with open(path) as f:
            # gpg-pubkey "packages" are the keys rpm imported, not packages.
            for p in {line.strip() for line in f if line.strip() and not line.startswith("gpg-pubkey-")}:
                if p in seen:
                    raise RuntimeError(f"{p} is in both {seen[p]} and {path}")
                seen[p] = path
    return sorted(seen)


def lock(image, paths):
    wanted = installed(paths)
    repos = read_repos(image)
    lines = [
        f"# The exact packages {image} is built from. Written by scripts/build/rpm-lock.py",
        "# lock: don't edit by hand. Renovate bumps a repository's revision when its",
        "# metadata changes, and .github/workflows/rpm-lock.yml then rewrites this file.",
        "#",
        "# repo  <name> <url> <metadata revision>",
        "# comps <repo> <path> <sha256>",
        "# rpm   <repo> <path> <sha256> <size>",
        "#",
        "# The last line seals the rest: its SHA-256. A Renovate bump breaks the",
        "# seal, which marks the file stale until RPM lock rewrites it.",
    ]
    found = {}
    comps = []
    for name, url in repos:
        revision, data = repomd(url)
        lines.append(f"repo {name} {url} {revision}")
        # Every repository's: Anaconda merges them, and AppStream's adds
        # packages to BaseOS's groups (@core).
        if "group" in data:
            loc, kind, digest = data["group"]
            if kind != "sha256":
                die(f"{url}: comps has a {kind} checksum, not sha256")
            comps.append(f"comps {name} {loc} {digest}")
        for nvra, (href, digest, size) in primary(url, data).items():
            found.setdefault(nvra, (name, href, digest, size))
    if not comps:
        die("no repository has a comps (group) file")
    missing = [p for p in wanted if p not in found]
    if missing:
        die("not in any repository: " + ", ".join(missing))
    lines.extend(comps)
    for p in wanted:
        name, href, digest, size = found[p]
        lines.append(f"rpm {name} {href} {digest} {size}")
    path = os.path.join(ROOT, "rpms", f"{image}.lock")
    body = "\n".join(lines) + "\n"
    with open(path, "w") as f:
        f.write(body + f"# Seal: {hashlib.sha256(body.encode()).hexdigest()}\n")
    print(f"{path}: {len(wanted)} packages")


def is_sealed(data):
    """Whether a lockfile's bytes end with a seal that matches the rest. Lines
    end at \n only, as lock() writes them."""
    if not data.endswith(b"\n"):
        return False
    cut = data.rfind(b"\n", 0, len(data) - 1) + 1
    m = SEAL.fullmatch(data[cut:].decode("ascii", "replace"))
    return bool(m) and hashlib.sha256(data[:cut]).hexdigest() == m[1]


def repo_lines(data):
    """A lockfile's repo lines [(name, url)], from its bytes, skipping any
    line that isn't one: parse_lock() is the strict reading."""
    found = []
    for line in data.decode("ascii", "replace").split("\n"):
        m = LINES["repo"].fullmatch(line)
        if m:
            found.append((m[1], m[2]))
    return found


def seal_state(image):
    """'fresh' when rpms/<image>.lock is as `lock` wrote it from
    rpms/<image>.repos as it is now, 'stale' when the lockfile has been
    edited since, has no seal, or lists other repositories than .repos (an
    added, removed or moved repository), 'missing' when there's none yet."""
    path = os.path.join(ROOT, "rpms", f"{image}.lock")
    if not os.path.exists(path):
        return "missing"
    with open(path, "rb") as f:
        data = f.read(MAX_LOCK + 1)
    if len(data) > MAX_LOCK or not is_sealed(data):
        return "stale"
    return "fresh" if repo_lines(data) == read_repos(image) else "stale"


def sealed(images):
    ok = True
    for image in images:
        path = f"rpms/{image}.lock"
        state = seal_state(image)
        if state == "fresh":
            print(f"{path}: sealed, as rpm-lock.py lock wrote it")
            continue
        ok = False
        if state == "missing":
            print(
                f"rpm-lock: {path} doesn't exist yet, as for a new image. The RPM lock workflow writes "
                "it on this branch (locally: RPM_LOCK=0 ./build.sh, then rpm-lock.py lock).",
                file=sys.stderr,
            )
            continue
        print(
            f"rpm-lock: {path} is stale: it changed after rpm-lock.py lock wrote it, as when Renovate "
            f"bumps a repository's revision, or rpms/{image}.repos changed since. The RPM lock workflow "
            "rewrites it on this branch "
            "(locally: RPM_LOCK=0 ./build.sh, then rpm-lock.py lock).",
            file=sys.stderr,
        )
    if not ok:
        sys.exit(1)


def parse_lock(data, path):
    """A lockfile's repo lines [(name, url)], comps lines [[repo, path,
    sha256]] and rpm lines [[repo, path, sha256]], from its bytes, or die()
    naming path."""
    if not re.fullmatch(rb"[\x20-\x7e\n]*", data) or not data.endswith(b"\n"):
        die(f"{path}: not lines of printable ASCII")
    repos, comps, rpms = [], [], []
    for n, line in enumerate(data.decode("ascii").split("\n")[:-1], 1):
        if line.startswith("#"):
            continue
        kind = line.split(" ", 1)[0]
        m = LINES[kind].fullmatch(line) if kind in LINES else None
        if not m or (kind != "repo" and any(seg in ("", ".", "..") for seg in m[2].split("/"))):
            die(f"{path}:{n}: not a repo, comps or rpm line: {line[:120]!r}")
        if kind == "repo":
            repos.append((m[1], m[2]))
        elif kind == "comps":
            comps.append([m[1], m[2], m[3]])
        else:
            rpms.append([m[1], m[2], m[3]])
    names = [name for name, _ in repos]
    if len(set(names)) != len(names):
        die(f"{path}: a repository has two repo lines")
    for repo, *_ in comps + rpms:
        if repo not in names:
            die(f"{path}: no repo line for {repo}")
    if not comps or not rpms:
        die(f"{path} has no comps or no rpm lines")
    return repos, comps, rpms


def read_checked(lock_path, repos_path):
    """parse_lock() of lock_path, whose repo lines must be exactly
    repos_path's repositories, in order. Whoever wrote or committed a
    lockfile, a build fetches only from the repositories a person reviewed
    in rpms/<image>.repos; the lockfile adds only revisions and digests."""
    with open(lock_path, "rb") as f:
        data = f.read(MAX_LOCK + 1)
    if len(data) > MAX_LOCK:
        die(f"{lock_path}: over {MAX_LOCK} bytes")
    repos, comps, rpms = parse_lock(data, lock_path)
    listed = read_repos_file(repos_path)
    if repos != listed:
        die(f"{lock_path}: its repo lines {repos} aren't {repos_path}'s {listed}")
    return data, repos, comps, rpms


def read_lock(image):
    path = os.path.join(ROOT, "rpms", f"{image}.lock")
    if not os.path.exists(path):
        die(f"{path} doesn't exist: run an unlocked build (RPM_LOCK=0 ./build.sh {image}) and rpm-lock.py lock")
    _, repos, comps, rpms = read_checked(path, os.path.join(ROOT, "rpms", f"{image}.repos"))
    return dict(repos), comps, rpms


def validate(lock_path, repos_path):
    data, repos, _, rpms = read_checked(lock_path, repos_path)
    if not is_sealed(data):
        die(f"{lock_path}: its seal doesn't match: not as rpm-lock.py lock wrote it")
    print(f"{lock_path}: {len(repos)} repositories, {len(rpms)} packages")


def check_installed(image, paths):
    _, _, rpms = read_lock(image)
    # Repositories name each file after its package's name-version-release.arch,
    # which lock() relies on too.
    locked = {os.path.basename(href).removesuffix(".rpm") for _, href, _ in rpms}
    have = set(installed(paths))
    missing, extra = sorted(locked - have), sorted(have - locked)
    for p in missing:
        print(f"rpm-lock: locked but not installed: {p}", file=sys.stderr)
    for p in extra:
        print(f"rpm-lock: installed but not locked: {p}", file=sys.stderr)
    if missing or extra:
        die(f"{' + '.join(paths)} doesn't match rpms/{image}.lock")
    print(f"{' + '.join(paths)}: the {len(have)} installed packages are exactly rpms/{image}.lock's")


def cached(cache, url, digest):
    """The path of url's file in the cache, downloading it if needed."""
    path = os.path.join(cache, digest[:2], digest)
    if os.path.exists(path):
        return path
    data = get(url)
    check(data, "sha256", digest, url)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return path


def merge_comps(paths, out):
    """Merge comps files as dnf does: a group in several gets every file's
    packages; anything else (categories, environments) is the first's."""

    def root(path):
        with open(path, "rb") as f:
            return ET.fromstring(decompress(f.read()))

    merged = root(paths[0])
    groups = {g.findtext("id"): g for g in merged.findall("group")}
    others = {(e.tag, e.findtext("id")) for e in merged if e.tag != "group"}
    for path in paths[1:]:
        for elem in root(path):
            if elem.tag != "group":
                if (elem.tag, elem.findtext("id")) not in others:
                    others.add((elem.tag, elem.findtext("id")))
                    merged.append(elem)
                continue
            gid = elem.findtext("id")
            if gid not in groups:
                groups[gid] = elem
                merged.append(elem)
                continue
            mine = groups[gid].find("packagelist")
            if mine is None:
                mine = ET.SubElement(groups[gid], "packagelist")
            have = {p.text for p in mine}
            for req in elem.findall("packagelist/packagereq"):
                if req.text not in have:
                    have.add(req.text)
                    mine.append(req)
    ET.ElementTree(merged).write(out, encoding="utf-8", xml_declaration=True)


def fetch(image, out):
    repos, comps, rpms = read_lock(image)
    # A stale lockfile's rpm lines are an old resolution under new revisions:
    # building from it is wasted work.
    if os.environ.get("RPM_LOCK_ALLOW_STALE") != "1" and seal_state(image) == "stale":
        die(
            f"rpms/{image}.lock is stale: it changed after rpm-lock.py lock wrote it, or rpms/{image}.repos did. "
            f"Rewrite it (RPM_LOCK=0 ./build.sh {image}, then rpm-lock.py lock), or let the RPM lock workflow."
        )
    cache = os.environ.get("RPM_CACHE") or os.path.join(os.path.expanduser("~"), ".cache", "alma-x86v2-xcp", "rpms")
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "Packages"))

    def one(entry):
        repo, href, digest = entry
        src = cached(cache, repos[repo] + href, digest)
        dst = os.path.join(out, "Packages", os.path.basename(href))
        if os.path.exists(dst):
            raise RuntimeError(f"two locked packages are both named {os.path.basename(href)}")
        shutil.copyfile(src, dst)

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for future in concurrent.futures.as_completed([pool.submit(one, e) for e in rpms]):
            future.result()
    merge_comps([cached(cache, repos[r] + h, d) for r, h, d in comps], os.path.join(out, "comps.xml"))
    out = os.path.abspath(out)
    subprocess.run(["createrepo_c", "--quiet", "--groupfile", os.path.join(out, "comps.xml"), out], check=True)
    print(f"{out}: {len(rpms)} locked packages for {image}")


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "lock":
        lock(sys.argv[2], sys.argv[3:])
    elif len(sys.argv) >= 4 and sys.argv[1] == "check":
        check_installed(sys.argv[2], sys.argv[3:])
    elif len(sys.argv) == 4 and sys.argv[1] == "fetch":
        fetch(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 3 and sys.argv[1] == "sealed":
        sealed(sys.argv[2:])
    elif len(sys.argv) == 4 and sys.argv[1] == "validate":
        validate(sys.argv[2], sys.argv[3])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        die(str(e))
