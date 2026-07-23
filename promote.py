#!/usr/bin/env python3
"""promote.py — build the PrintMe Docker image from the git-tracked tree.

"Up to speed on the git repository" means the image is built from exactly what
git has committed at a ref (default HEAD) — never from stray local files, caches,
or uncommitted edits. It does this by streaming `git archive <ref>` straight into
`docker build -` (stdin tarball), so the build context IS the committed tree.

Usage:
    python promote.py                       # build printme:latest from HEAD
    python promote.py --tag printme:v1.2    # custom tag
    python promote.py --ref release          # build a branch/tag/commit
    python promote.py --build-arg GO2RTC_VERSION=v1.9.9
    python promote.py --push                 # docker push after a successful build

Exit codes: 0 ok, 1 usage/precondition failure, 2 build/push failure.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"promote: {msg}", file=sys.stderr)
    raise SystemExit(code)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, capturing text output; never raises on non-zero."""
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


def require_tools() -> None:
    for tool in ("git", "docker"):
        if shutil.which(tool) is None:
            die(f"`{tool}` not found on PATH.")


def git_root() -> str:
    r = run(["git", "rev-parse", "--show-toplevel"])
    if r.returncode != 0:
        die("not inside a git repository — run `git init`, commit the Docker files, "
            "then re-run promote.py. (This build uses only committed files.)")
    return r.stdout.strip()


def resolve_ref(ref: str) -> str:
    """Turn a ref (HEAD/branch/tag) into a concrete commit; fail clearly if unknown."""
    r = run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    if r.returncode != 0:
        die(f"ref '{ref}' does not resolve to a commit. Nothing committed yet? "
            f"Try: git add -A && git commit -m 'init'")
    return r.stdout.strip()


def ensure_committed(ref: str, path: str) -> None:
    """Verify a required file exists in the tree at `ref` (not just on disk)."""
    r = run(["git", "cat-file", "-e", f"{ref}:{path}"])
    if r.returncode != 0:
        die(f"'{path}' is not committed at {ref}. The image is built from committed "
            f"state, so commit it first:  git add {path} && git commit")


def warn_if_dirty(root: str) -> None:
    r = run(["git", "status", "--porcelain"], cwd=root)
    dirty = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if dirty:
        print("promote: NOTE — working tree has uncommitted changes; they are "
              "EXCLUDED from this image (it is built from committed state):",
              file=sys.stderr)
        for ln in dirty[:20]:
            print(f"          {ln}", file=sys.stderr)
        if len(dirty) > 20:
            print(f"          ... and {len(dirty) - 20} more", file=sys.stderr)


def build(ref: str, commit: str, tag: str, build_args: list[str], root: str) -> None:
    docker_cmd = ["docker", "build", "-t", tag,
                  "--label", f"org.opencontainers.image.revision={commit}"]
    for ba in build_args:
        docker_cmd += ["--build-arg", ba]
    docker_cmd.append("-")  # read build context (tarball) from stdin

    print(f"promote: building {tag} from {ref} ({commit[:12]})")
    # git archive <ref> | docker build ... -
    archive = subprocess.Popen(
        ["git", "archive", "--format=tar", ref], cwd=root, stdout=subprocess.PIPE)
    assert archive.stdout is not None
    builder = subprocess.Popen(docker_cmd, stdin=archive.stdout)
    archive.stdout.close()  # let git see SIGPIPE if docker dies
    builder.communicate()
    archive.wait()

    if archive.returncode not in (0, None):
        die("git archive failed.", 2)
    if builder.returncode != 0:
        die("docker build failed.", 2)
    print(f"promote: built {tag}")


def push(tag: str) -> None:
    print(f"promote: pushing {tag}")
    if subprocess.run(["docker", "push", tag]).returncode != 0:
        die("docker push failed.", 2)
    print(f"promote: pushed {tag}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", default="printme:latest", help="image tag (default: printme:latest)")
    ap.add_argument("--ref", default="HEAD", help="git ref to build (default: HEAD)")
    ap.add_argument("--build-arg", action="append", default=[], metavar="KEY=VALUE",
                    help="passed through to docker build (repeatable)")
    ap.add_argument("--push", action="store_true", help="docker push after a successful build")
    args = ap.parse_args()

    require_tools()
    root = git_root()
    commit = resolve_ref(args.ref)
    ensure_committed(args.ref, "Dockerfile")
    warn_if_dirty(root)
    build(args.ref, commit, args.tag, args.build_arg, root)
    if args.push:
        push(args.tag)


if __name__ == "__main__":
    main()
