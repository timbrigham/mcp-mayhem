"""Pinned copies of public repositories, held as bare partial git clones.

Why git and not GitHub's zip archives (measured 2026-12-24): an archive is OUTPUT of the repo's
own .gitattributes (export-ignore drops files, export-subst and eol rewrite bytes), so an id
hashed from it is not always the id git holds. Here git supplies the ids. It is also smaller:
one commit's tree costs a few KB, only wanted blobs are fetched, and versions share objects.

NOTHING FETCHED IS EVER EXECUTED OR CHECKED OUT. The clones are bare, git runs with no user or
system-wide hooks or credentials, and only blobs are read back.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Iterator, Optional

REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9._-]+")
SHA_RE = re.compile(r"[0-9a-f]{40}")
SHORT_RE = re.compile(r"[0-9a-f]{7,39}")
REF_RE = re.compile(r"(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}")
FETCH_BATCH = 20_000


class RepoError(Exception):
    """`what` failed; `satisfied_when` says what would succeed."""

    def __init__(self, what: str, satisfied_when: str, error_type: str = "usage"):
        super().__init__(what)
        self.satisfied_when = satisfied_when
        self.error_type = error_type


class GitStore:
    def __init__(self, copies: Path, url_template: str = "https://github.com/{repo}.git",
                 protocols: str = "https"):
        self.copies = Path(copies)
        self.url_template = url_template
        self.protocols = protocols

    def dir(self, repo: str) -> Path:
        if not REPO_RE.fullmatch(repo):
            raise RepoError("%r is not owner/name" % repo, "repo is GitHub's owner/name")
        # Lower case: GitHub names are case-insensitive, and so is the Windows file system.
        return self.copies / (repo.lower().replace("/", "__") + ".git")

    def _env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        # No user config: no identity, no credential helper, no url rewrites, no hooks path.
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
                   GIT_ALLOW_PROTOCOL=self.protocols, GIT_NO_LAZY_FETCH="1", LC_ALL="C")
        return env

    def _git(self, repo: str, *args: str, stdin: Optional[bytes] = None,
             timeout: int = 3600) -> bytes:
        d = self.dir(repo)
        cmd = ["git", "-c", "credential.helper=", "-c", "core.hooksPath=" + os.devnull,
               "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "pack.threads=2",
               "--git-dir", str(d), *args]
        try:
            p = subprocess.run(cmd, input=stdin if stdin is not None else b"", env=self._env(),
                               capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RepoError("git %s on %s passed %d s" % (args[0], repo, timeout),
                            "the same request, retried", "unavailable")
        if p.returncode:
            err = p.stderr.decode("utf-8", "replace").strip()
            raise RepoError("git %s on %s failed: %s" % (args[0], repo, err[-600:]),
                            "GitHub serves this repository and commit to an anonymous reader",
                            "repo")
        return p.stdout

    def has_copy(self, repo: str) -> bool:
        return (self.dir(repo) / "HEAD").is_file()

    def sizes(self) -> dict[Path, int]:
        """Bytes on disk of each copy. A file git removes meanwhile counts as nothing."""
        out = {}
        for d in self.copies.glob("*.git"):
            out[d] = 0
            for root, _, names in os.walk(d):
                for n in names:
                    try:
                        out[d] += os.stat(os.path.join(root, n)).st_size
                    except OSError:
                        pass
        return out

    def upstream_has(self, repo: str, shas: list[str]) -> bool:
        """Whether upstream would supply every one of these commits again. Asked from an empty
        clone: the real copy would answer from what it already holds."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            empty = GitStore(Path(tmp), self.url_template, self.protocols)
            try:
                empty._init(repo)
                empty._git(repo, "fetch", "-q", "--depth=1", "--no-tags", "--filter=tree:0",
                           "--no-write-fetch-head", "origin", *shas, timeout=300)
            except RepoError:
                return False
        return True

    def drop(self, d: Path) -> bool:
        """Delete one copy. Renamed first, so no reader meets a half-deleted one; False when a
        reader has it open (Windows refuses the rename)."""
        gone = d.with_suffix(".dropped")
        try:
            if d.exists():
                self._rmtree(gone)
                d.rename(gone)
        except OSError:
            return False
        self._rmtree(gone)
        return True

    @staticmethod
    def _rmtree(d: Path) -> None:
        def force(fn, path, _):                  # git marks its object files read-only
            try:
                os.chmod(path, stat.S_IWRITE)
                fn(path)
            except OSError:
                pass
        if d.exists():
            shutil.rmtree(d, onerror=force)

    def _init(self, repo: str) -> None:
        if self.has_copy(repo):
            return
        self.copies.mkdir(parents=True, exist_ok=True)
        d = self.dir(repo)
        subprocess.run(["git", "init", "-q", "--bare", "--template=", str(d)], env=self._env(),
                       check=True, capture_output=True, timeout=60)
        for k, v in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                     ("remote.origin.url", self.url_template.format(repo=repo)),
                     ("remote.origin.promisor", "true"),
                     ("remote.origin.partialclonefilter", "blob:none")):
            self._git(repo, "config", k, v)

    # ---------------------------------------------------------------- network

    def resolve(self, repo: str, ref: str) -> str:
        """Full commit id for a full id, a short id, or a branch/tag/HEAD."""
        if SHA_RE.fullmatch(ref):
            return ref
        self._init(repo)
        if SHORT_RE.fullmatch(ref):
            # Commits only (tree:0), every branch and tag: the ONLY anonymous way to expand a
            # short id that also proves it belongs to this repo and is unambiguous there.
            # --unshallow: versions already held came without history, and git then treats their
            # older commits as absent, so a real id "matches 0 commits" (measured 2026-12-24).
            # It is an error on a copy that is not shallow.
            deep = ["--unshallow"] if (self.dir(repo) / "shallow").is_file() else []
            self._git(repo, "fetch", "-q", *deep, "--filter=tree:0", "--no-write-fetch-head", "origin",
                      "+refs/heads/*:refs/names/heads/*", "+refs/tags/*:refs/names/tags/*")
            ids = self._git(repo, "rev-parse", "--disambiguate=" + ref).decode().split()
            types = self._git(repo, "cat-file", "--batch-check=%(objecttype)",
                              stdin="\n".join(ids).encode() + b"\n").decode().split("\n")
            commits = [i for i, t in zip(ids, types) if t == "commit"]
            if len(commits) != 1:
                raise RepoError(
                    "short id %s matches %d commits on the branches and tags of %s"
                    % (ref, len(commits), repo),
                    "the full 40-character commit id is given, or the id is paired with the "
                    "repository that contains it", "validation")
            return commits[0]
        if not REF_RE.fullmatch(ref):
            raise RepoError("%r is not a commit id, branch or tag" % ref,
                            "ref is a 7 to 40 character lower-case hex id, a branch, a tag or HEAD")
        out = self._git(repo, "ls-remote", "origin", ref, "refs/heads/" + ref,
                        "refs/tags/" + ref, "refs/tags/" + ref + "^{}").decode()
        rows = dict(reversed(l.split("\t")) for l in out.splitlines() if "\t" in l)
        for name in ("HEAD" if ref == "HEAD" else None, "refs/tags/" + ref + "^{}",
                     "refs/tags/" + ref, "refs/heads/" + ref):
            if name in rows:
                return rows[name]
        raise RepoError("%s has no branch or tag %r" % (repo, ref),
                        "ref names a branch, tag or commit that exists upstream", "validation")

    def fetch_tree(self, repo: str, sha: str) -> list[tuple[str, str]]:
        """[(path, blob id)] of every regular file in the commit, without fetching contents."""
        self._init(repo)
        try:
            self._git(repo, "ls-tree", "-r", sha)
        except RepoError:
            # --refetch: resolving a short id leaves commits here WITHOUT their trees, and a
            # plain fetch then answers "already have it" (found by test, 2026-12-24).
            self._git(repo, "fetch", "-q", "--refetch", "--depth=1", "--no-tags",
                      "--filter=blob:none", "--no-write-fetch-head", "origin", "%s:refs/held/%s" % (sha, sha))
        self._git(repo, "update-ref", "refs/held/" + sha, sha)
        if self._git(repo, "cat-file", "-t", sha).strip() != b"commit":
            raise RepoError("%s is not a commit" % sha, "ref is a commit id", "validation")
        out = []
        for row in self._git(repo, "ls-tree", "-r", "-z", sha).split(b"\0"):
            if row:
                meta, path = row.split(b"\t", 1)
                mode, kind, oid = meta.decode().split()
                if kind == "blob" and mode != "120000":       # no submodules, no symlinks
                    out.append((path.decode("utf-8", "replace"), oid))
        return out

    def commit_date(self, repo: str, sha: str) -> str:
        return self._git(repo, "show", "-s", "--format=%cI", sha).decode().strip()

    def missing(self, repo: str, oids: Iterable[str]) -> list[str]:
        oids = list(oids)
        if not oids or not self.has_copy(repo):
            return oids
        out = self._git(repo, "cat-file", "--batch-check=%(objecttype)",
                        stdin="\n".join(oids).encode() + b"\n").decode().splitlines()
        return [o for o, t in zip(oids, out) if t != "blob"]

    def fetch_blobs(self, repo: str, oids: Iterable[str]) -> None:
        self._init(repo)
        need = self.missing(repo, oids)
        for k in range(0, len(need), FETCH_BATCH):
            self._git(repo, "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "--no-tags",
                      "--no-write-fetch-head", "--filter=blob:none", "--stdin", "origin",
                      stdin="\n".join(need[k:k + FETCH_BATCH]).encode() + b"\n")
        left = self.missing(repo, need)
        if left:
            raise RepoError("%d of %d files did not arrive from %s, first %s"
                            % (len(left), len(need), repo, left[0]),
                            "the same request, retried", "unavailable")

    # ---------------------------------------------------------------- local reads

    def read_blobs(self, repo: str, oids: Iterable[str]) -> Iterator[tuple[str, Optional[bytes]]]:
        """Stream contents held locally; None for one that is not. Never touches the network."""
        oids = list(oids)
        if not oids:
            return
        if not self.has_copy(repo):
            for o in oids:
                yield o, None
            return
        p = subprocess.Popen(["git", "--git-dir", str(self.dir(repo)), "cat-file", "--batch"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=self._env())
        try:
            for o in oids:                       # one at a time: no pipe can fill and deadlock
                p.stdin.write(o.encode() + b"\n")
                p.stdin.flush()
                head = p.stdout.readline().split()
                if len(head) == 3 and head[1] == b"blob":
                    data = p.stdout.read(int(head[2]))
                    p.stdout.read(1)
                    yield o, data
                elif not head:
                    raise RepoError("git stopped while reading %s" % repo,
                                    "the same request, retried", "unavailable")
                else:
                    yield o, None
        finally:
            p.stdin.close()
            p.stdout.close()
            p.wait()
