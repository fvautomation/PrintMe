#!/usr/bin/env python3
"""promote.py — build the PrintMe image from committed git state, then deploy it.

One command does it all: build → recreate the running container → verify.

"Up to speed on the git repository" means the image is built from exactly what
git has committed at a ref (default HEAD) — never from stray local files, caches,
or uncommitted edits. It does this by streaming `git archive <ref>` straight into
`docker build -` (stdin tarball), so the build context IS the committed tree.
Because the source is the committed tree, the provenance stamped into the image
(git_sha) is honest and never "-dirty", even when your working tree has edits.

After a successful build it runs `docker compose up -d` so the running `printme`
container is recreated from the freshly built `printme:latest` image (compose
detects the new image id and recreates), then polls GET /health until the running
process reports the commit it was built from — so "I don't see my changes" turns
into a clear pass/fail instead of a guess.

IMPORTANT: the image is built from COMMITTED state, so commit before promoting or
your working-tree edits will NOT be deployed. Uncommitted files are listed as a
NOTE and excluded.

Usage:
    python promote.py                       # build+deploy+verify printme:latest from HEAD
    python promote.py --ref release         # build a branch/tag/commit
    python promote.py --no-deploy           # build only (old behavior), no restart
    python promote.py --no-verify           # build+deploy but skip the /health check
    python promote.py --url http://host:8888/health   # override the health URL
    python promote.py --build-arg GO2RTC_VERSION=v1.9.9
    python promote.py --push                # docker push after a successful build

Exit codes: 0 ok, 1 usage/precondition, 2 build/push failure, 3 deploy/verify failure.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Deploy is delegated to docker compose, which pins this image tag; keep the
# default --tag in sync with docker-compose.yml's `image:`.
COMPOSE_IMAGE = "printme:latest"
DEFAULT_HEALTH_URL = "http://localhost:8888/health"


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
              "EXCLUDED from this image (it is built from committed state). "
              "Commit them first if you want them deployed:",
              file=sys.stderr)
        for ln in dirty[:20]:
            print(f"          {ln}", file=sys.stderr)
        if len(dirty) > 20:
            print(f"          ... and {len(dirty) - 20} more", file=sys.stderr)


def build(ref: str, commit: str, tag: str, build_args: list[str], root: str) -> None:
    # Stamp provenance so the running app's /health reports the exact commit this
    # image was built from (mirrors scripts/deploy.ps1). User-supplied --build-arg
    # values come last so they can override these defaults.
    build_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    provenance = [f"GIT_SHA={commit[:12]}", f"BUILD_TIME={build_time}"]

    docker_cmd = ["docker", "build", "-t", tag,
                  "--label", f"org.opencontainers.image.revision={commit}"]
    for ba in provenance + build_args:
        docker_cmd += ["--build-arg", ba]
    docker_cmd.append("-")  # read build context (tarball) from stdin

    print(f"promote: building {tag} from {ref} ({commit[:12]}, built {build_time})")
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


def deploy(root: str) -> None:
    """Recreate the running container from the freshly built image.

    `docker compose up -d` (no --build) reuses the image we just built and
    recreates the container because its image id changed — it does NOT rebuild
    from the working tree, so the committed-only guarantee is preserved.
    """
    print("promote: deploying - docker compose up -d")
    if subprocess.run(["docker", "compose", "up", "-d"], cwd=root).returncode != 0:
        die("docker compose up failed — container not updated.", 3)
    print("promote: container recreated from the new image")


def verify(url: str, expected_sha: str, timeout: float = 90.0) -> None:
    """Poll /health until it reports expected_sha, or fail after `timeout` seconds."""
    print(f"promote: verifying {url} reports git_sha {expected_sha} "
          f"(up to {int(timeout)}s while the container boots)...")
    deadline = time.monotonic() + timeout
    last = "no response yet"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 (local URL)
                data = json.loads(resp.read().decode("utf-8"))
            running = data.get("git_sha", "?")
            if running == expected_sha:
                print(f"promote: verified - running git_sha {running} "
                      f"(version {data.get('version', '?')}, "
                      f"built {data.get('build_time', '?')})")
                return
            last = f"running git_sha={running}, still waiting for {expected_sha}"
        except (urllib.error.URLError, ConnectionError, OSError, ValueError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(3)
    die(f"health check did not confirm {expected_sha} within {int(timeout)}s "
        f"(last: {last}). The container may still be starting — re-check {url}.", 3)


def push(tag: str) -> None:
    print(f"promote: pushing {tag}")
    if subprocess.run(["docker", "push", tag]).returncode != 0:
        die("docker push failed.", 2)
    print(f"promote: pushed {tag}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", default=COMPOSE_IMAGE,
                    help=f"image tag (default: {COMPOSE_IMAGE})")
    ap.add_argument("--ref", default="HEAD", help="git ref to build (default: HEAD)")
    ap.add_argument("--build-arg", action="append", default=[], metavar="KEY=VALUE",
                    help="passed through to docker build (repeatable)")
    ap.add_argument("--no-deploy", action="store_true",
                    help="build only; do not recreate the running container")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the post-deploy GET /health check")
    ap.add_argument("--url", default=DEFAULT_HEALTH_URL,
                    help=f"health URL to verify (default: {DEFAULT_HEALTH_URL})")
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

    if args.no_deploy:
        return
    if args.tag != COMPOSE_IMAGE:
        print(f"promote: NOTE — docker compose runs '{COMPOSE_IMAGE}', but you built "
              f"'{args.tag}'; the deploy will NOT use your custom tag. Skipping deploy.",
              file=sys.stderr)
        return

    deploy(root)
    if not args.no_verify:
        verify(args.url, commit[:12])


if __name__ == "__main__":
    main()
