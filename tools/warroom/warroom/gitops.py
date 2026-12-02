"""Git/worktree handling. War Room only ever removes worktrees/branches it owns."""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from functools import wraps
from dataclasses import dataclass
from pathlib import Path

from .lanes import OrderedLock
from .realgit import resolve_git
from .shell import Runner, transient


class GitError(Exception):
    pass


class InspectContextFailure(GitError):
    """A valid inspect could not emit a bounded context row."""


class GitTransient(GitError):
    """A remote git call failed in a way asking again can fix (timeout, network); nothing was decided."""


class ResourceFenced(GitTransient):
    """A resource is protected by an unresolved earlier Git/Node child (#3773): ask again on a later tick.

    Never converted into ERROR/PAUSED, a Retry-budget spend or a fake result: handlers that catch GitError re-raise it.
    """


class Stage2AmendRejected(GitError):
    """The official Stage 2 `amend` refused the submitted input itself (exit 2, family "input"); nothing was written
    (#6555). Every other amend failure is a plain GitError: the judgment stands and must not be asked for again."""


class RefineAmendRejected(GitError):
    """A refinement Stage CLI's `amend` refused the submitted delta itself (exit 2, family "input"); nothing was
    written (#6555). Every other failure is a plain GitError, exactly as for `Stage2AmendRejected`."""


class FastForwardRace(GitTransient):
    """The PR or remote branch moved while a safe PR-head fast-forward was being checked."""


class FastForwardBlocked(GitError):
    """A PR-head fast-forward would violate worktree ownership or preserve a protected artifact change."""


class CleanupBlocked(Exception):
    """Removal would risk data loss or touch something War Room does not own."""


class IntegrationBlocked(Exception):
    """A shared fix cannot be brought into a batch worktree safely (conflict, wrong state); nothing was changed."""


@dataclass(frozen=True)
class VerifyOutcome:
    """Result of a Batch/Shard verify (#2154). `failure` = {family, errors, total} only for a deterministic rows/accounting
    failure (exit 2 with a fully valid JSON line); every other failure leaves it None (unclassified)."""
    ok: bool
    tail: str
    failure: dict | None = None
    code: int | None = None


VERIFY_FAMILIES = ("rows", "accounting")


def parse_verify_failure(code: int, out: str) -> dict | None:
    """The structured failure of `verify --json`, or None unless exit 2 AND the single JSON line is entirely valid."""
    if code != 2:
        return None
    try:
        data = json.loads(out.strip())
    except ValueError:
        return None
    if (not isinstance(data, dict) or set(data) != {"version", "ok", "family", "errors", "total"}
            or data["version"] != 1 or data["ok"] is not False or data["family"] not in VERIFY_FAMILIES):
        return None
    errors = data["errors"]
    if (not isinstance(errors, list) or not errors or not all(isinstance(e, str) and e.strip() for e in errors)
            or type(data["total"]) is not int or data["total"] != len(errors)):
        return None
    return {"family": data["family"], "errors": errors, "total": data["total"]}


SCRATCH_DIR = ".warroom-scratch"   # the AI's throw-away files; never part of a batch and never blocks a worktree check


_RESOURCE = {"repo_lock": "repo", "verify_lock": "verify"}


def _locked(name):
    """Hold a shared resource over the whole operation, not individual Git commands."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(self, *args, **kwargs):
            resource = _RESOURCE[name]
            self._fence_gate(resource)       # a fenced resource defers the work to the next tick before waiting on a lock
            with getattr(self, name):
                self._fence_gate(resource)   # a fence can appear while this thread waited for the lock
                return fn(self, *args, **kwargs)
        return wrapped
    return decorate


NODE_HEAP_MB = 8192


def _with_node_heap(env: dict) -> dict:
    """Admission/Stage 2 CLIs load every approved Relation/Drop; that outgrows node's default ~4 GB heap (#6088).
    An explicit operator `--max-old-space-size` is kept."""
    options = str((env or {}).get("NODE_OPTIONS") or "")
    if "--max-old-space-size" in options:
        return env
    return {**env, "NODE_OPTIONS": f"{options} --max-old-space-size={NODE_HEAP_MB}".strip()}


class Git:
    fence = None   # crash fence (#3773); stays None for a Git built without it

    def __init__(self, runner: Runner, repo_root: Path, env: dict, worktrees_dir: Path, fence=None):
        self.r, self.root, self.env = runner, Path(repo_root), _with_node_heap(env)
        self.fence = fence   # crash fence (#3773); None keeps the pre-fence behaviour exactly
        self.worktrees_dir = Path(worktrees_dir)
        self.repo_lock = OrderedLock(4, reentrant=True, name="repo")
        self.verify_lock = OrderedLock(3, name="verify")
        self._bin = resolve_git(env)   # never the (cache-poisonable) xcrun stub

    def _fence_gate(self, resource: str) -> None:
        if self.fence is not None:
            self.fence.check({resource})   # ResourceFenced(GitTransient): re-evaluated on a later tick

    @property
    def bin(self) -> str:
        """The verified Git; with none usable, fail instead of letting a bare `git` find the stub."""
        if not self._bin:
            raise GitError("git: 사용할 수 있는 실제 Git 실행 파일을 찾지 못했습니다 (xcrun stub은 제외됨)")
        return self._bin

    def _git(self, *args, cwd=None, check=True, timeout=300, net=False):
        """`net=True` marks a remote-access call: its transient failure is a GitTransient (ask again), not a verdict."""
        res = self.r.run([self.bin, *args], cwd=cwd or self.root, env=self.env, timeout=timeout)
        if check and not res.ok:
            msg = f"git {' '.join(args)}: {res.err.strip() or res.out.strip()}"
            raise (GitTransient(msg) if net and transient(res) else GitError(msg))
        return res

    @_locked("repo_lock")
    def fetch_base(self, base: str) -> str:
        self._git("fetch", "origin", base, net=True)
        return self._git("rev-parse", f"origin/{base}").out.strip()

    @_locked("repo_lock")
    def create_worktree(self, path: Path, branch: str, base: str) -> None:
        path = Path(path)
        if path.exists():
            raise GitError(f"worktree path already exists (not ours to reuse): {path}")
        if self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                     check=False).ok:
            raise GitError(f"local branch already exists: {branch}")
        remote = self._git("ls-remote", "--exit-code", "--heads", "origin", branch, check=False)
        if remote.ok:   # code 0: the branch exists; code 2: it does not; anything else is NOT evidence of absence
            raise GitError(f"remote branch already exists: {branch}")
        if remote.code != 2:
            why = f"git ls-remote {branch}: {remote.err.strip() or remote.out.strip() or remote.code}"
            raise GitTransient(why) if transient(remote) else GitError(why)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.ignore_scratch()
        self._git("worktree", "add", "-b", branch, str(path), f"origin/{base}")

    @_locked("repo_lock")
    def create_worktree_at(self, path: Path, branch: str, commit: str) -> None:
        """Create an owned branch at an already verified immutable commit, without resolving a moving base ref."""
        if not re.fullmatch(r"[a-f0-9]{40}", commit or ""):
            raise GitError("worktree commit must be a 40-character lowercase SHA")
        self._git("cat-file", "-e", f"{commit}^{{commit}}")
        path = Path(path)
        if path.exists():
            raise GitError(f"worktree path already exists (not ours to reuse): {path}")
        if self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).ok:
            raise GitError(f"local branch already exists: {branch}")
        remote = self._git("ls-remote", "--exit-code", "--heads", "origin", branch, check=False)
        if remote.ok:
            raise GitError(f"remote branch already exists: {branch}")
        if remote.code != 2:
            why = f"git ls-remote {branch}: {remote.err.strip() or remote.out.strip() or remote.code}"
            raise GitTransient(why) if transient(remote) else GitError(why)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.ignore_scratch()
        self._git("worktree", "add", "-b", branch, str(path), commit)

    def worktree_gitdir(self, path: Path) -> Path:
        """Absolute Git admin directory of the War Room-owned linked worktree at `path`, or GitError (fail closed).

        Invariant: the result is exactly `<repo common dir>/worktrees/<entry>` of a worktree War Room created, asked
        of git itself and confirmed by the entry's back-pointer to `path`; never the repo's `.git`, never a guess.
        """
        path = Path(path)
        try:
            path.resolve().relative_to(self.worktrees_dir.resolve())
        except ValueError:
            raise GitError(f"worktree가 War Room 디렉터리 밖에 있습니다: {path}")
        if not path.is_dir() or self.registered(path) is None:
            raise GitError(f"War Room이 등록한 worktree가 아닙니다: {path}")
        out = self._git("rev-parse", "--absolute-git-dir", cwd=path, check=False)
        text = out.out.strip()
        if not out.ok or not text or "\n" in text or any(ord(c) < 32 for c in text):
            raise GitError(f"worktree의 Git 관리 디렉터리를 조회할 수 없습니다: {path}: {out.err.strip()[:200]}")
        gitdir = Path(text)
        common = self._git("rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        if not gitdir.is_absolute() or not common.ok or not common.out.strip():
            raise GitError(f"Git 관리 디렉터리 경로가 절대 경로가 아닙니다: {text}")
        worktrees = Path(common.out.strip()).resolve() / "worktrees"
        resolved = gitdir.resolve()
        if resolved.parent != worktrees or not resolved.is_dir():
            raise GitError(f"Git 관리 디렉터리가 저장소의 linked worktree 항목이 아닙니다: {text}")
        try:
            owner = Path((resolved / "gitdir").read_text("utf-8").strip()).resolve()
        except OSError as e:
            raise GitError(f"worktree 항목의 소유 경로를 확인할 수 없습니다: {resolved}: {e}")
        if owner != (path.resolve() / ".git"):
            raise GitError(f"Git 관리 디렉터리({resolved})가 이 worktree({path})의 것이 아닙니다.")
        return resolved

    def head(self, path: Path) -> str:
        return self._git("rev-parse", "HEAD", cwd=path).out.strip()

    def file_at_revision(self, path: Path, revision: str, name: str) -> bytes:
        if not re.fullmatch(r"[a-f0-9]{40}", revision) or not re.fullmatch(r"data/relations/relation-\d{3}\.jsonl", name):
            raise GitError("invalid foreign Relation revision or path")
        return self._git("show", f"{revision}:{name}", cwd=path).out.encode("utf-8")

    def remote_head(self, branch: str) -> str | None:
        """Actual SHA of origin's `branch` (None: no such remote branch); raises GitError if it cannot be queried."""
        res = self._git("ls-remote", "--heads", "origin", f"refs/heads/{branch}", net=True)
        for line in res.out.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{branch}":
                return sha.strip()
        return None

    @_locked("repo_lock")
    def ignore_scratch(self) -> None:
        """Keep SCRATCH_DIR out of `git status` in every worktree (shared info/exclude); idempotent."""
        exclude = Path(self._git("rev-parse", "--path-format=absolute", "--git-path", "info/exclude").out.strip())
        line = f"/{SCRATCH_DIR}/"
        try:
            have = exclude.read_text("utf-8").splitlines() if exclude.exists() else []
            if line not in have:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                with exclude.open("a", encoding="utf-8") as fh:
                    fh.write(("" if not have or exclude.read_text("utf-8").endswith("\n") else "\n") + line + "\n")
        except OSError as e:
            raise GitError(f"info/exclude를 갱신할 수 없습니다: {e}")

    def commit_paths(self, path: Path, rels: list[str], message: str, *, allow_empty: bool = False) -> str:
        """Commit exactly `rels` (Supervisor-owned finalization). Any other change is refused untouched."""
        out = self.dirty(path)
        changed = {line[3:].strip() for line in out.splitlines() if line.strip()}
        if (not changed and not allow_empty) or changed != set(rels):
            raise GitError(f"커밋 대상이 의도한 파일 {sorted(rels)}과 다릅니다 (변경: {sorted(changed)}) — 아무것도 커밋하지 않았습니다")
        if not changed:
            self._git("commit", "--allow-empty", "-q", "-m", message, cwd=path)
            return self.head(path)
        self._git("add", "--", *rels, cwd=path)
        self._git("commit", "-q", "-m", message, cwd=path)
        return self.head(path)

    def is_committed(self, path: Path, rel: str) -> bool:
        """`rel` is tracked at HEAD with no change in the worktree (and nothing else is dirty)."""
        if self.dirty(path).strip():
            return False
        return self._git("cat-file", "-e", f"HEAD:{rel}", cwd=path, check=False).ok

    def changed_paths(self, path: Path) -> set[str]:
        """Worktree paths changed from HEAD, including untracked files."""
        return {line[3:].strip() for line in self.dirty(path).splitlines() if line.strip()}

    def commit_subject(self, path: Path) -> str:
        return self._git("show", "-s", "--format=%s", "HEAD", cwd=path).out.strip()

    def commit_parent(self, path: Path) -> str | None:
        res = self._git("rev-parse", "HEAD^", cwd=path, check=False)
        return res.out.strip() if res.ok else None

    def is_candidate_child(self, path: Path, base_sha: str, rel: str) -> bool:
        """HEAD is a direct child of `base_sha` that changed exactly `rel` (our own interrupted Candidate commit)."""
        parent = self._git("rev-parse", "HEAD^", cwd=path, check=False)
        if not parent.ok or parent.out.strip() != base_sha:
            return False
        files = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD", cwd=path, check=False)
        return files.ok and files.out.split() == [rel]

    def push_branch(self, path: Path, branch: str) -> None:
        """Plain push of HEAD to a not-yet-existing remote branch. Never forced; a moved remote is the caller's ERROR."""
        self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=path, timeout=600, net=True)

    def push_owned_fix(self, path: Path, branch: str, remote_sha: str, local: str) -> None:
        """Plain push of an owned, committed review fix the AI could not push itself (C/D/A/B fix runs).

        Only a clean, registered worktree whose HEAD strictly descends from the verified remote/PR HEAD is pushed.
        No force: a remote that moved meanwhile rejects the push and stays the caller's decision.
        """
        path = Path(path)
        if self.registered(path) != branch:
            raise FastForwardBlocked(f"worktree가 소유 브랜치 {branch!r}로 등록되어 있지 않습니다")
        if (dirty := self.dirty(path)).strip():
            raise FastForwardBlocked(f"worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        if self.head(path) != local or local == remote_sha or not self.is_ancestor(remote_sha, local, path=path):
            raise FastForwardBlocked("local HEAD가 원격 PR HEAD의 후손이 아니어서 push하지 않습니다")
        if self.remote_head(branch) != remote_sha:
            raise FastForwardRace("push 직전에 원격 브랜치가 이동했습니다")
        self._git("push", "origin", f"{local}:refs/heads/{branch}", cwd=path, timeout=600, net=True)

    @_locked("repo_lock")
    def fast_forward(self, path: Path, sha: str) -> str:
        """Move the worktree's branch forward to `sha` (a descendant of HEAD) without rewriting any commit."""
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise GitError("invalid fast-forward target")
        if not self.is_ancestor(self.head(path), sha, path=path):
            raise GitError("fast-forward target does not descend from the worktree HEAD")
        self._git("merge", "--ff-only", sha, cwd=path)
        return self.head(path)

    def dirty(self, path: Path) -> str:
        self.ignore_scratch()
        return self._git("status", "--porcelain=v1", "--untracked-files=all", cwd=path).out

    def registered(self, path: Path) -> str | None:
        """Branch checked out at `path` according to git, or None if unregistered."""
        out = self._git("worktree", "list", "--porcelain").out
        cur, branch = None, None
        for line in out.splitlines() + [""]:
            if line.startswith("worktree "):
                cur, branch = Path(line[9:]).resolve(), None
            elif line.startswith("branch "):
                branch = line[7:].removeprefix("refs/heads/")
            elif not line and cur is not None:
                if cur == Path(path).resolve():
                    return branch or ""
                cur = None
        return None

    def _sync_to_pr_head(self, path: Path, local: str, pr_head_sha: str) -> None:
        """Fast-forward a clean worktree to the merged PR HEAD (e.g. GitHub "Update branch" added commits).

        Only a fast-forward is ever done: a local HEAD that is not an ancestor of the PR HEAD is
        preserved and blocks cleanup. No reset, rebase or force.
        """
        desc = f"local HEAD {local[:10]} != merged PR HEAD {pr_head_sha[:10]}"
        have = self._git("cat-file", "-e", f"{pr_head_sha}^{{commit}}", cwd=path, check=False).ok
        if not have:
            with self.repo_lock:
                fetched = self._git("fetch", "origin", pr_head_sha, cwd=path, check=False)
            if not fetched.ok:
                if transient(fetched):   # the network, not the worktree: ask again, never a Cleanup verdict
                    raise GitTransient(f"git fetch origin {pr_head_sha[:10]}: {fetched.err.strip()[:200]}")
                raise CleanupBlocked(f"{desc} (merged PR HEAD를 가져올 수 없음)")
        if not self._git("merge-base", "--is-ancestor", local, pr_head_sha, cwd=path, check=False).ok:
            raise CleanupBlocked(f"{desc} (local HEAD가 PR HEAD의 조상이 아님)")
        if not self._git("merge", "--ff-only", pr_head_sha, cwd=path, check=False).ok:
            raise CleanupBlocked(f"{desc} (fast-forward 실패)")
        if self.head(path) != pr_head_sha:
            raise CleanupBlocked(f"{desc} (동기화 후에도 불일치)")

    def fast_forward_open_pr(self, path: Path, branch: str, pr_head_sha: str, protected_paths: set[str],
                             *, recheck=None) -> str:
        """Fast-forward an owned, clean PR worktree to one already-verified open PR HEAD.

        The caller supplies the exact files owned by the PR and a GitHub recheck that runs after fetching the target.
        Network/API races are retryable; ownership, dirty state, divergence, and protected-file changes stop safely.
        """
        path = Path(path)
        if self.registered(path) != branch:
            raise FastForwardBlocked(f"worktree가 소유 브랜치 {branch!r}로 등록되어 있지 않습니다")
        try:
            self.worktree_gitdir(path)
        except ResourceFenced:
            raise
        except GitError as e:
            raise FastForwardBlocked(str(e)) from e
        if (dirty := self.dirty(path)).strip():
            raise FastForwardBlocked(f"worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        if not protected_paths:
            raise FastForwardBlocked("PR의 보호 산출물 경로를 확인할 수 없습니다")

        local = self.head(path)
        remote = self.remote_head(branch)
        if remote is None:
            raise FastForwardBlocked(f"원격 소유 브랜치 {branch}가 없습니다")
        if remote != pr_head_sha:
            raise FastForwardRace(f"PR HEAD와 원격 소유 브랜치가 달라졌습니다 ({pr_head_sha} / {remote})")
        if local == pr_head_sha:
            return local

        with self.repo_lock:
            self._git("fetch", "origin", pr_head_sha, cwd=path, timeout=600, net=True)
        if not self._git("cat-file", "-e", f"{pr_head_sha}^{{commit}}", cwd=path, check=False).ok:
            raise FastForwardBlocked(f"원격 PR HEAD {pr_head_sha}를 commit으로 확인할 수 없습니다")
        if not self._git("merge-base", "--is-ancestor", local, pr_head_sha, cwd=path, check=False).ok:
            raise FastForwardBlocked(f"local HEAD {local}가 PR HEAD {pr_head_sha}의 조상이 아닙니다")

        diff = self._git("diff", "--name-only", "-z", "--no-renames", local, pr_head_sha, "--", cwd=path)
        changed = {p for p in diff.out.split("\0") if p}
        altered = sorted(changed & protected_paths)
        if altered:
            raise FastForwardBlocked("PR Update branch가 보호 산출물을 변경했습니다: " + ", ".join(altered))

        # Recheck GitHub after fetch, then the live ref immediately before changing the worktree.
        if recheck is not None:
            recheck()
        if self.registered(path) != branch or self.head(path) != local:
            raise FastForwardBlocked("FF 직전에 worktree 소유권 또는 local HEAD가 바뀌었습니다")
        if (dirty := self.dirty(path)).strip():
            raise FastForwardBlocked(f"FF 직전에 worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        current_remote = self.remote_head(branch)
        if current_remote is None:
            raise FastForwardBlocked(f"FF 직전에 원격 소유 브랜치 {branch}가 사라졌습니다")
        if current_remote != pr_head_sha:
            raise FastForwardRace(f"FF 직전에 원격 브랜치가 이동했습니다 ({pr_head_sha} / {current_remote})")

        if not self._git("merge", "--ff-only", pr_head_sha, cwd=path, check=False).ok:
            raise FastForwardBlocked("git merge --ff-only가 실패했습니다")
        if self.head(path) != pr_head_sha:
            raise FastForwardBlocked("fast-forward 후 local HEAD가 확인한 PR HEAD와 다릅니다")
        if (dirty := self.dirty(path)).strip():
            raise FastForwardBlocked(f"fast-forward 후 worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        return local

    @_locked("repo_lock")
    def remove_owned(self, path: Path, branch: str, pr_head_sha: str, *,
                     cleanup_proof: dict | None = None, on_verified=None) -> None:
        """Remove worktree + local branch only if provably ours, clean and fully merged.

        `pr_head_sha` is the merged PR's final HEAD; squash merges make ancestry
        checks unreliable, so the invariant is local HEAD == the HEAD GitHub merged.
        A local HEAD that is a strict ancestor of it is fast-forwarded first. Before
        removing a registered worktree, `on_verified` durably records the clean/HEAD
        ownership proof. That record is required to resume a partially completed
        removal whether Git dropped the registration or deleted the checkout first.
        """
        raw_path = Path(os.path.abspath(path))
        if raw_path.is_symlink():
            raise CleanupBlocked(f"worktree path is a symlink (preserved): {raw_path}")
        path = raw_path.resolve()
        try:
            path.relative_to(self.worktrees_dir.resolve())
        except ValueError:
            raise CleanupBlocked(f"worktree is outside War Room's directory: {path}")

        registered = self.registered(path)
        if registered == branch:
            if not path.is_dir():
                if path.exists():
                    raise CleanupBlocked(f"registered worktree path is occupied by a non-directory (preserved): {path}")
                self._retry_registered_missing_checkout(path, branch, pr_head_sha, cleanup_proof)
                return
            if (d := self.dirty(path)).strip():
                if not self._cleanup_proof_matches(path, branch, pr_head_sha, cleanup_proof):
                    raise CleanupBlocked(f"uncommitted changes in worktree without matching cleanup proof:\n"
                                         f"{d.strip()[:400]}")
                if self.head(path) != pr_head_sha:
                    raise CleanupBlocked(f"registered worktree HEAD moved from proven merged PR HEAD "
                                         f"{pr_head_sha}; preserved")
                ref = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
                if not ref.ok or ref.out.strip() != pr_head_sha:
                    raise CleanupBlocked(f"local branch {branch} moved from proven merged PR HEAD "
                                         f"{pr_head_sha}; preserved")
                missing = self._partial_tree_status(path, self._common_dir(), pr_head_sha)
                actual = self._git("status", "--porcelain=v1", "--untracked-files=all", "--no-renames", "-z",
                                   cwd=path).out
                actual_missing = []
                for record in actual.split("\0"):
                    if not record:
                        continue
                    if len(record) < 4 or record[2] != " " or record[0] != " " or record[1] != "D":
                        raise CleanupBlocked("registered worktree has changes beyond proven tracked-file deletions "
                                             "(preserved)")
                    actual_missing.append(record[3:])
                if not missing or set(actual_missing) != set(missing):
                    raise CleanupBlocked("registered worktree deletions do not match the proven PR HEAD "
                                         "(preserved)")
                self._restore_partial_deletions(path, pr_head_sha, missing)
                if (d := self.dirty(path)).strip():
                    raise CleanupBlocked(f"worktree is still dirty after restoring proven partial deletions:\n"
                                         f"{d.strip()[:400]}")
            local = self.head(path)
            if local != pr_head_sha:
                self._sync_to_pr_head(path, local, pr_head_sha)
            if self.head(path) != pr_head_sha:
                raise CleanupBlocked(f"worktree HEAD does not match merged PR HEAD {pr_head_sha}")
            if (d := self.dirty(path)).strip():
                raise CleanupBlocked(f"uncommitted changes after HEAD synchronization:\n{d.strip()[:400]}")
            if on_verified is not None:
                on_verified()
            res = self._git("worktree", "remove", str(path), check=False)
            if not res.ok:
                detail = res.err.strip() or res.out.strip() or f"exit {res.code}"
                raise GitError(f"git worktree remove {path} (exit={res.code}; {detail}); "
                               "cleanup proof is saved, so Retry can resume cleanup without rerunning production")
            self._delete_owned_branch(branch, pr_head_sha)
            return

        if registered is not None:
            raise CleanupBlocked(f"worktree is registered with a different branch (expected {branch}, got {registered!r})")
        self._remove_partial(path, branch, pr_head_sha, cleanup_proof)

    @_locked("repo_lock")
    def remove_diagnosis_worktree(self, path: Path, branch: str, base_sha: str) -> None:
        """Non-force removal of a Maintainer worktree that never committed (a diagnosis-only result, #3326). Idempotent:
        a re-entry after the removal already happened only finishes the branch. Anything unexpected is preserved."""
        raw = Path(os.path.abspath(path))
        if raw.is_symlink():
            raise CleanupBlocked(f"worktree path is a symlink (preserved): {raw}")
        path = raw.resolve()
        try:
            path.relative_to(self.worktrees_dir.resolve())
        except ValueError:
            raise CleanupBlocked(f"worktree is outside War Room's directory: {path}")
        ref = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        tip = ref.out.strip() if ref.ok else None
        if not path.exists() and self.registered(path) is None:
            if tip not in (None, base_sha):
                raise CleanupBlocked(f"local branch {branch} moved from the diagnosed base {base_sha}; preserved")
            if tip:
                self._delete_branch_nonforce(branch)
            return
        if self.registered(path) != branch or not path.is_dir():
            raise CleanupBlocked(f"worktree is not registered to owned branch {branch} (preserved): {path}")
        if self.head(path) != base_sha or tip != base_sha:
            raise CleanupBlocked(f"worktree or branch moved from the diagnosed base {base_sha}; preserved")
        if (d := self.dirty(path)).strip():
            raise CleanupBlocked(f"uncommitted changes in the diagnosed worktree (preserved):\n{d.strip()[:400]}")
        res = self._git("worktree", "remove", str(path), check=False)   # never --force
        if not res.ok:
            raise GitError(f"git worktree remove {path} (exit={res.code}; {res.err.strip() or res.out.strip()})")
        if self.registered(path) is not None:
            raise CleanupBlocked(f"Git did not remove the worktree registration (preserved): {path}")
        self._delete_branch_nonforce(branch)

    def _delete_branch_nonforce(self, branch: str) -> None:
        """`git branch -d`: Git itself refuses a branch whose commits are not merged elsewhere (never `-D`)."""
        res = self._git("branch", "-d", branch, check=False)
        if not res.ok:
            raise CleanupBlocked(f"Git refused to delete local branch {branch} without force (preserved): "
                                 f"{res.err.strip() or res.out.strip()}")

    def _retry_registered_missing_checkout(self, path: Path, branch: str, pr_head_sha: str,
                                           proof: dict | None) -> None:
        """Retry non-force removal when Git registration survives but its checkout was already deleted."""
        if not self._cleanup_proof_matches(path, branch, pr_head_sha, proof):
            raise CleanupBlocked("registered worktree checkout is missing and no matching durable cleanup proof exists; "
                                 "the admin entry and branch are preserved for manual verification")
        if path.exists() or path.is_symlink():
            raise CleanupBlocked(f"missing checkout path became occupied during cleanup (preserved): {path}")

        common = self._common_dir()
        admin = self._registered_admin_entry(path, common)
        branch_ref = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        if not branch_ref.ok or branch_ref.out.strip() != pr_head_sha:
            raise CleanupBlocked(f"local branch {branch} moved from proven merged PR HEAD {pr_head_sha}; preserved")
        head_file, common_file = admin / "HEAD", admin / "commondir"
        if any(item.is_symlink() or not item.is_file() for item in (head_file, common_file)):
            raise CleanupBlocked(f"registered worktree admin metadata is missing or unexpected (preserved): {admin}")
        try:
            head_ref = head_file.read_text("utf-8").strip()
            common_pointer = common_file.read_text("utf-8").strip()
        except (OSError, UnicodeError) as e:
            raise CleanupBlocked(f"cannot verify registered worktree admin metadata (preserved): {e}")
        if head_ref != f"ref: refs/heads/{branch}":
            raise CleanupBlocked(f"registered worktree admin HEAD does not point to owned branch {branch}; preserved")
        if (admin / common_pointer).resolve() != common:
            raise CleanupBlocked(f"registered worktree admin entry points to a different common directory; preserved")
        admin_head = self._git(f"--git-dir={admin}", "rev-parse", "--verify", "HEAD", check=False)
        if not admin_head.ok or admin_head.out.strip() != pr_head_sha:
            raise CleanupBlocked(f"registered worktree admin HEAD differs from proven merged PR HEAD {pr_head_sha}; "
                                 "preserved")
        if path.exists() or path.is_symlink():
            raise CleanupBlocked(f"missing checkout path became occupied during cleanup (preserved): {path}")

        # Git can safely drop the stale registration when its checkout is already absent. Keep this non-force: the
        # proof, back-pointer, admin HEAD, local branch and absent destination must all agree first.
        res = self._git("worktree", "remove", str(path), check=False)
        if not res.ok:
            detail = res.err.strip() or res.out.strip() or f"exit {res.code}"
            raise GitError(f"git worktree remove {path} (exit={res.code}; {detail}); "
                           "cleanup proof is saved, so Retry can resume cleanup without rerunning production")
        if self.registered(path) is not None or self._registered_admin_entry(path, common, required=False):
            raise CleanupBlocked(f"Git did not remove the proven stale worktree registration (preserved): {path}")
        self._delete_owned_branch(branch, pr_head_sha)

    def _registered_admin_entry(self, path: Path, common: Path, *, required: bool = True) -> Path | None:
        """Find exactly one admin entry whose gitdir back-pointer names this worktree's .git file."""
        root = common / "worktrees"
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError as e:
            raise CleanupBlocked(f"cannot inspect registered worktree admin entries (preserved): {e}")
        expected = (path / ".git").resolve()
        matches = []
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            pointer = entry / "gitdir"
            if pointer.is_symlink() or not pointer.is_file():
                continue
            try:
                owner = Path(pointer.read_text("utf-8").strip()).resolve()
            except (OSError, UnicodeError) as e:
                raise CleanupBlocked(f"cannot read worktree admin back-pointer (preserved): {pointer}: {e}")
            if owner == expected:
                matches.append(entry.resolve())
        if len(matches) == 1:
            return matches[0]
        if not matches and not required:
            return None
        if len(matches) > 1:
            raise CleanupBlocked(f"multiple Git admin entries point to the missing worktree (preserved): {path}")
        raise CleanupBlocked(f"no Git admin entry points to the missing worktree (preserved): {path}")

    def _delete_owned_branch(self, branch: str, pr_head_sha: str) -> None:
        ref = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        if not ref.ok:
            return
        if ref.out.strip() != pr_head_sha:
            raise CleanupBlocked(f"local branch {branch} moved from merged PR HEAD {pr_head_sha}; preserved")
        self._git("branch", "-D", branch)

    def _common_dir(self) -> Path:
        common = self._git("rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        if not common.ok or not common.out.strip():
            raise CleanupBlocked(f"Git common directory cannot be verified: {common.err.strip()[:200]}")
        path = Path(common.out.strip()).resolve()
        if not path.is_absolute():
            raise CleanupBlocked(f"Git common directory is not absolute: {common.out.strip()[:200]}")
        return path

    def _has_admin_entry(self, path: Path, common: Path) -> bool:
        worktrees = common / "worktrees"
        expected_gitfile = path / ".git"
        try:
            entries = list(worktrees.iterdir()) if worktrees.exists() else []
        except OSError as e:
            raise CleanupBlocked(f"cannot inspect Git worktree admin entries: {e}")
        for entry in entries:
            if entry.name == path.name:
                return True
            try:
                raw = (entry / "gitdir").read_text("utf-8").strip()
                owner = Path(raw).resolve()
            except (OSError, UnicodeError):
                continue
            if owner == expected_gitfile.resolve():
                return True
        return False

    def _verify_partial_gitfile(self, path: Path, common: Path) -> None:
        gitfile = path / ".git"
        if not gitfile.exists() and not gitfile.is_symlink():
            return
        if gitfile.is_symlink() or not gitfile.is_file():
            raise CleanupBlocked(f"partial worktree has an unexpected .git entry (preserved): {gitfile}")
        try:
            lines = gitfile.read_text("utf-8").splitlines()
        except (OSError, UnicodeError) as e:
            raise CleanupBlocked(f"cannot verify partial worktree .git pointer (preserved): {e}")
        if len(lines) != 1 or not lines[0].startswith("gitdir: "):
            raise CleanupBlocked(f"partial worktree has an invalid .git pointer (preserved): {gitfile}")
        gitdir = Path(lines[0][8:]).resolve()
        if gitdir.parent != (common / "worktrees").resolve() or gitdir.name != path.name:
            raise CleanupBlocked(f"partial worktree .git pointer does not match its expected admin entry: {gitfile}")
        if gitdir.exists():
            raise CleanupBlocked(f"partial worktree Git admin entry still exists (manual check): {gitdir}")

    def _partial_tree_status(self, path: Path, common: Path, pr_head_sha: str) -> list[str]:
        """Read the residual tree against the recorded PR HEAD using a temporary index.

        Missing tracked files are consistent with an interrupted directory removal. Any
        modified, type-changed, or untracked path is ambiguous and blocks deletion.
        """
        with tempfile.TemporaryDirectory(prefix="warroom-cleanup-") as tmp:
            env = dict(self.env)
            env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
            env["GIT_OPTIONAL_LOCKS"] = "0"
            prefix = [self.bin, f"--git-dir={common}", f"--work-tree={path}"]
            read = self.r.run(prefix + ["read-tree", pr_head_sha], cwd=self.root, env=env, timeout=120)
            if not read.ok:
                detail = read.err.strip() or read.out.strip() or f"exit {read.code}"
                raise CleanupBlocked(f"cannot prepare a read-only PR HEAD comparison for residual worktree: {detail}")
            status = self.r.run(prefix + ["status", "--porcelain=v1", "--untracked-files=all", "--no-renames", "-z"],
                                cwd=self.root, env=env, timeout=120)
            if not status.ok:
                detail = status.err.strip() or status.out.strip() or f"exit {status.code}"
                raise CleanupBlocked(f"cannot inspect residual worktree against merged PR HEAD: {detail}")
            rows, missing = [], []
            for record in status.out.split("\0"):
                if not record:
                    continue
                if len(record) < 4:
                    raise CleanupBlocked("cannot parse merged PR worktree status; residual worktree is preserved")
                rows.append(record[:2] + " " + record[3:])
                if record[1] == "D":
                    missing.append(record[3:])
            files = self.r.run(prefix + ["ls-files", "--stage", "-z"], cwd=self.root, env=env, timeout=120)
            if not files.ok:
                detail = files.err.strip() or files.out.strip() or f"exit {files.code}"
                raise CleanupBlocked(f"cannot enumerate merged PR files for residual cleanup: {detail}")
            tracked = {}
            for record in files.out.split("\0"):
                if not record:
                    continue
                metadata, sep, name = record.partition("\t")
                fields = metadata.split()
                if not sep or len(fields) != 3:
                    raise CleanupBlocked("cannot parse merged PR file list; residual worktree is preserved")
                tracked[os.fsdecode(name)] = fields[0]
        # `git status` omits ignored files. Walk the actual checkout as well, so an ignored or empty untracked item
        # cannot be erased by rmtree. The one repository-defined throw-away scratch directory is already excluded
        # from the regular clean gate and is safe to discard with this owned worktree.
        tracked_dirs = set()
        for rel in tracked:
            parts = rel.split("/")
            tracked_dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))

        def inspect(directory: Path, prefix: str = "") -> None:
            try:
                entries = list(os.scandir(directory))
            except OSError as e:
                raise CleanupBlocked(f"cannot inspect residual worktree contents at {directory}: {e}")
            for entry in entries:
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                if not prefix and rel == ".git":
                    continue   # verified separately as a stale pointer to the now-absent admin entry
                if rel == SCRATCH_DIR or rel.startswith(SCRATCH_DIR + "/"):
                    if entry.is_dir(follow_symlinks=False):
                        inspect(Path(entry.path), rel)
                    continue
                if rel not in tracked and rel not in tracked_dirs:
                    raise CleanupBlocked(f"residual worktree contains untracked/ignored data (preserved): {rel}")
                is_dir = entry.is_dir(follow_symlinks=False)
                if rel in tracked and (is_dir or tracked[rel] == "160000"):
                    raise CleanupBlocked(f"tracked file has an unexpected directory/submodule residual (preserved): {rel}")
                if rel in tracked_dirs and not is_dir:
                    raise CleanupBlocked(f"tracked directory has an unexpected file residual (preserved): {rel}")
                if is_dir:
                    inspect(Path(entry.path), rel)

        inspect(path)
        # The temporary index is based on the merged PR HEAD while the repository's
        # primary HEAD may be a squash merge. Ignore X (index-vs-HEAD) and inspect
        # only Y (index-vs-worktree): a missing file is expected during removal;
        # every other worktree change is ambiguous.
        unexpected = [row for row in rows if len(row) < 2 or row[1] not in (" ", "D")]
        if unexpected:
            raise CleanupBlocked("residual worktree has changes outside partial deletion (preserved):\n"
                                 + "\n".join(unexpected[:12]))
        return missing

    @staticmethod
    def _cleanup_proof_matches(path: Path, branch: str, pr_head_sha: str, proof: dict | None) -> bool:
        expected = {"version": 1, "path": str(path), "branch": branch, "head_sha": pr_head_sha,
                    "remove_started": True}
        return isinstance(proof, dict) and all(proof.get(k) == v for k, v in expected.items())

    def _restore_partial_deletions(self, path: Path, pr_head_sha: str, paths: list[str]) -> None:
        """Restore only proven missing tracked paths so registered Git can perform its normal non-force removal."""
        with tempfile.TemporaryDirectory(prefix="warroom-cleanup-restore-") as tmp:
            pathspec = Path(tmp) / "paths"
            try:
                pathspec.write_bytes(b"".join(os.fsencode(rel) + b"\0" for rel in paths))
            except OSError as e:
                raise CleanupBlocked(f"cannot prepare exact tracked-file restoration list: {e}")
            self._git("--literal-pathspecs", "restore", f"--source={pr_head_sha}", "--worktree",
                      f"--pathspec-from-file={pathspec}", "--pathspec-file-nul", cwd=path)

    def _remove_partial(self, path: Path, branch: str, pr_head_sha: str, proof: dict | None) -> None:
        if not self._cleanup_proof_matches(path, branch, pr_head_sha, proof):
            raise CleanupBlocked("worktree registration is missing and no matching durable clean/HEAD/ownership "
                                 "cleanup proof exists; residual files and branch are preserved. Verify the saved "
                                 "batch path, branch, PR HEAD, and local changes with the repository owner before "
                                 "retrying cleanup")
        root = self.worktrees_dir.resolve()
        if path.parent.resolve() != root:
            raise CleanupBlocked(f"partial worktree is not a direct child of War Room's directory: {path}")
        if path.is_symlink():
            raise CleanupBlocked(f"partial worktree path is a symlink (preserved): {path}")
        common = self._common_dir()
        if self.registered(path) is not None:
            raise CleanupBlocked(f"partial worktree registration changed during cleanup (preserved): {path}")
        if self._has_admin_entry(path, common):
            raise CleanupBlocked(f"Git still has a worktree admin entry for this path (manual check): {path}")

        ref = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        if path.exists():
            if not path.is_dir():
                raise CleanupBlocked(f"partial worktree path is not a directory (preserved): {path}")
            if not ref.ok or ref.out.strip() != pr_head_sha:
                raise CleanupBlocked(f"partial worktree still exists but local branch {branch} does not point to "
                                     f"merged PR HEAD {pr_head_sha}; preserved")
            self._verify_partial_gitfile(path, common)
            self._partial_tree_status(path, common, pr_head_sha)
            try:
                shutil.rmtree(path)
            except OSError as e:
                raise CleanupBlocked(f"partial worktree removal failed; files and branch are preserved for Retry: {e}")
        elif ref.ok and ref.out.strip() != pr_head_sha:
            raise CleanupBlocked(f"local branch {branch} moved from merged PR HEAD {pr_head_sha}; preserved")

        self._delete_owned_branch(branch, pr_head_sha)

    # ---- operator Clear: discard ONE owned batch (explicitly confirmed, unlike post-merge cleanup) ----
    def verify_owned(self, path: Path, branch: str) -> bool:
        """Fail closed unless `path` is this batch's War Room worktree. True: it exists and is verified; False: it is
        already gone and git no longer registers it (a resumed Clear). Anything else raises CleanupBlocked."""
        path = Path(path)
        try:
            rel = path.resolve().relative_to(self.worktrees_dir.resolve())
        except ValueError:
            raise CleanupBlocked(f"worktree가 War Room 디렉터리 밖에 있습니다: {path}")
        if not rel.parts:
            raise CleanupBlocked(f"War Room worktree 루트 자체는 대상이 아닙니다: {path}")
        reg = self.registered(path)
        if not path.exists():
            if reg is not None:
                raise CleanupBlocked(f"worktree 경로는 없지만 git에 등록되어 있습니다(수동 확인 필요): {path}")
            if self._git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).ok:
                raise CleanupBlocked(f"worktree는 없지만 로컬 브랜치가 존재합니다 (수동 확인 필요): {branch}")
            return False
        if reg != branch:
            raise CleanupBlocked(f"worktree가 소유 브랜치 {branch}로 등록되어 있지 않습니다 (등록: {reg!r})")
        try:
            self.worktree_gitdir(path)
        except ResourceFenced:
            raise
        except GitError as e:
            raise CleanupBlocked(str(e))
        return True

    def delete_remote_branch(self, branch: str, expected_sha: str) -> None:
        """Delete origin's `branch` only if it still points at `expected_sha` (lease)."""
        self._git("push", "origin", f"--force-with-lease=refs/heads/{branch}:{expected_sha}",
                  "--delete", f"refs/heads/{branch}")

    @_locked("repo_lock")
    def discard_owned(self, path: Path, branch: str) -> None:
        """Remove the verified worktree (tracked-dirty and untracked files included) and its local branch; only these."""
        if not self.verify_owned(path, branch):
            return
        self._git("worktree", "remove", "--force", str(path))
        if self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).ok:
            self._git("branch", "-D", branch)

    # ---- applying a merged shared fix to a paused batch (Issue #1555) -----------------------------------------------
    def _owned(self, path: Path) -> Path:
        path = Path(path)
        try:
            path.resolve().relative_to(self.worktrees_dir.resolve())
        except ValueError:
            raise IntegrationBlocked(f"worktree가 War Room 디렉터리 밖에 있습니다: {path}")
        if not path.is_dir():
            raise IntegrationBlocked(f"worktree 경로가 없습니다: {path}")
        return path

    def contains(self, path: Path, sha: str) -> bool:
        """True iff commit `sha` is an ancestor of (or equal to) the worktree's HEAD."""
        return self._git("merge-base", "--is-ancestor", sha, "HEAD", cwd=path, check=False).ok

    def is_ancestor(self, ancestor: str, descendant: str, *, path: Path | None = None) -> bool:
        return self._git("merge-base", "--is-ancestor", ancestor, descendant, cwd=path, check=False).ok

    def merge_base(self, path: Path, left: str, right: str) -> str:
        """The single best common ancestor of two commits, as seen from `path`."""
        sha = self._git("merge-base", left, right, cwd=path).out.strip()
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise GitError(f"merge-base {left} {right} returned no commit")
        return sha

    def commit_in_range(self, base: str, commit: str, head: str, *, path: Path | None = None) -> bool:
        """Whether `commit` is a merged ancestor after `base` and included by `head`."""
        if not all(re.fullmatch(r"[a-f0-9]{40}", sha or "") for sha in (base, commit, head)):
            raise GitError("commit range requires 40-character lowercase commit IDs")
        return self.is_ancestor(base, commit, path=path) and self.is_ancestor(commit, head, path=path)

    def changed_files(self, sha: str) -> list[str]:
        """Paths a merged PR changed (first-parent diff of its merge/squash commit on the base branch)."""
        out = self._git("diff", "--name-only", f"{sha}^1", sha).out
        return [p for p in out.splitlines() if p]

    def changed_between(self, old: str, new: str) -> list[str]:
        """Paths that differ between two master commits (GitError if `old` is not available locally).

        `--no-renames`: a moved file is its old path deleted plus its new path added, so a verify input moved out of
        a watched location is still reported under its original path."""
        return [p for p in self._git("diff", "--name-only", "--no-renames", old, new).out.splitlines() if p]

    def has_deleted_id_relation_rows(self, old: str, new: str, *, path: Path | None = None) -> bool:
        """Cheaply detect candidate-covering ID Relation deletions before loading the affected candidate scopes."""
        diff = self._git("diff", "--no-renames", "--unified=0", old, new, "--",
                         "data/relations/relation-*.jsonl", cwd=path).out
        relation_file = False
        for line in diff.splitlines():
            if line.startswith("diff --git "):
                match = re.match(r"diff --git a/\S+ b/(\S+)$", line)
                relation_file = bool(match and re.fullmatch(r"data/relations/relation-\d{3}\.jsonl", match.group(1)))
            elif relation_file and line.startswith("-") and not line.startswith("---"):
                try:
                    row = json.loads(line[1:])
                except json.JSONDecodeError as error:
                    raise GitError(f"removed Relation line is not valid JSON: {error}") from error
                if isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key]
                                                 for key in ("id", "sid", "tid", "tsid")):
                    return True
        return False

    def stage2_affected_relation_shards(self, old: str, new: str) -> set[str]:
        """Resolve changed Relation rows to the Canonical shards owning their source/target Senses."""
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "affected-shards", "--from", old,
                          "--to", new, "--json"], cwd=self.root, env=self.env, timeout=900)
        if not res.ok:
            raise GitError(f"admission-cli affected-shards 실패: {' '.join((res.err or res.out).split())[-300:]}")
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise GitError("admission-cli affected-shards exited 0 without JSON output")
        if (not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("ok") is not True
                or payload.get("from") != old or payload.get("to") != new
                or not isinstance(payload.get("shards"), list)
                or any(not isinstance(shard, str) or not re.fullmatch(r"\d{3}", shard) for shard in payload["shards"])):
            raise GitError("admission-cli affected-shards returned an invalid report")
        return set(payload["shards"])

    def stage2_affected_relation_shards_many(self, old_shas: list[str], new: str) -> dict[str, set[str]]:
        """Resolve Relation row owners for several cached change points with one Canonical scan."""
        if not old_shas:
            return {}
        args = ["node", "scripts/relation/admission-cli.mjs", "affected-shards-batch"]
        for old in old_shas:
            args.extend(["--from-sha", old])
        args.extend(["--to", new, "--json"])
        res = self.r.run(args, cwd=self.root, env=self.env, timeout=900)
        if not res.ok:
            raise GitError(f"admission-cli affected-shards-batch 실패: {' '.join((res.err or res.out).split())[-300:]}")
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise GitError("admission-cli affected-shards-batch exited 0 without JSON output")
        reports = payload.get("by_from") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("ok") is not True or payload.get("to") != new
                or not isinstance(reports, list) or len(reports) != len(old_shas)):
            raise GitError("admission-cli affected-shards-batch returned an invalid report")
        result = {}
        for report in reports:
            if not isinstance(report, dict):
                raise GitError("admission-cli affected-shards-batch returned an invalid owner set")
            old, shards = report.get("from"), report.get("shards")
            if (old not in old_shas or old in result or not isinstance(shards, list)
                    or any(not isinstance(shard, str) or not re.fullmatch(r"\d{3}", shard) for shard in shards)):
                raise GitError("admission-cli affected-shards-batch returned an invalid owner set")
            result[old] = set(shards)
        if set(result) != set(old_shas):
            raise GitError("admission-cli affected-shards-batch omitted a change point")
        return result

    def integrate(self, path: Path, branch: str, base: str, sha: str) -> str:
        """Bring the merged shared fix `sha` into the paused batch worktree and return the resulting HEAD.

        Invariant: only a commit that is already on `origin/<base>` is merged, as a plain merge into a worktree that
        War Room owns and that is on its own branch. No reset, rebase, force, stash or checkout. Uncommitted and
        partial output files stay as they are (git refuses a merge that would touch them). Any conflict or refusal
        aborts the merge, leaves the worktree exactly as it was, and raises IntegrationBlocked. Idempotent: a HEAD
        that already contains `sha` is returned unchanged.
        """
        path = self._owned(path)
        if self.registered(path) != branch:
            raise IntegrationBlocked(f"worktree가 브랜치 {branch}에 등록되어 있지 않습니다")
        with self.repo_lock:
            self._git("fetch", "origin", base, net=True)   # transient failures remain retryable
            if not self._git("merge-base", "--is-ancestor", sha, f"origin/{base}", check=False).ok:
                raise IntegrationBlocked(f"{sha[:10]}이 origin/{base}에 포함되어 있지 않습니다")
        if self._git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=path, check=False).ok:
            raise IntegrationBlocked("worktree에 진행 중인 merge가 있습니다")
        if self.contains(path, sha):
            return self.head(path)
        before = self.head(path)
        res = self._git("merge", "--no-edit", sha, cwd=path, check=False)
        if not res.ok:
            self._git("merge", "--abort", cwd=path, check=False)
            if self.head(path) != before:   # defensive: an aborted merge must leave HEAD untouched
                raise IntegrationBlocked(f"merge 실패 후 HEAD가 변경되어 있습니다: {before[:10]} → {self.head(path)[:10]}")
            raise IntegrationBlocked(f"merge 충돌 또는 거부: {(res.err or res.out).strip()[:300]}")
        if not self.contains(path, sha):
            raise IntegrationBlocked("merge 후에도 수정 commit이 HEAD에 포함되지 않았습니다")
        return self.head(path)

    _DATA_FILE = re.compile(r"data/(?:relations/relation|relation-drops/drop)-\d{3}\.jsonl")

    def replay_relation_merge(self, path: Path, branch: str, base: str, sha: str, owned: set[str],
                              checkpoint: str | None = None, timeout: int = 900,
                              relations_only: bool = False, drops_only: bool = False) -> tuple[str, dict]:
        """Merge `sha` (on origin/<base>) into an owned PR worktree, rebuilding shared shard data by relation key (#8784).

        Every shard Relation/Drop file both sides changed since their merge base is replayed by the official CLI: a Stage 2
        Part through `admission-cli replay` (its checkpoint keeps verify/amend exact), any other PR through `replay-cli`.
        Only `owned` data files may need it, and no other path may conflict; otherwise the merge is aborted, the worktree
        is left exactly as it was and IntegrationBlocked is raised. Returns the merge commit and the CLI report.
        `relations_only` (#9929) replays a Relation-only Stage PR with `replay-cli --relations-only`: no Candidate or Drop
        file is read, and a Drop file the PR changed is a scope error of the CLI. `drops_only` (D1, #10338) adds
        `--drops-only`: the PR may only remove rows, and no other shard's Relation file is read.
        """
        path = self._owned(path)
        if self.registered(path) != branch:
            raise IntegrationBlocked(f"worktree가 브랜치 {branch}에 등록되어 있지 않습니다")
        if (dirty := self.dirty(path)).strip():
            raise IntegrationBlocked(f"worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        with self.repo_lock:
            self._git("fetch", "origin", base, net=True)
            if not self._git("merge-base", "--is-ancestor", sha, f"origin/{base}", check=False).ok:
                raise IntegrationBlocked(f"{sha[:10]}이 origin/{base}에 포함되어 있지 않습니다")
        if self._git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=path, check=False).ok:
            raise IntegrationBlocked("worktree에 진행 중인 merge가 있습니다")
        before = self.head(path)
        if self.contains(path, sha):
            return before, {"status": "no-op"}
        common = self.merge_base(path, before, sha)

        def data_changes(old, new):
            out = self._git("diff", "--name-only", "--no-renames", old, new, "--", "data/relations", "data/relation-drops",
                            cwd=path).out
            return {p for p in out.splitlines() if self._DATA_FILE.fullmatch(p)}

        shared = sorted(data_changes(common, before) & data_changes(common, sha))
        if not shared:
            raise IntegrationBlocked("PR과 기준 브랜치가 함께 바꾼 shard Relation/Drop 파일이 없어 relation replay 대상이 아닙니다")
        if set(shared) - owned:
            raise IntegrationBlocked("PR 소유가 아닌 shard 데이터 파일도 함께 바뀌었습니다: " + ", ".join(sorted(set(shared) - owned)))

        def abort(message):
            self._git("merge", "--abort", cwd=path, check=False)
            if self.head(path) != before or self.dirty(path).strip():
                raise IntegrationBlocked(f"{message}; merge 중단 후 worktree가 원래 상태와 다릅니다")
            raise IntegrationBlocked(message)

        self._git("merge", "--no-commit", "--no-ff", sha, cwd=path, check=False)
        if not self._git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=path, check=False).ok:
            abort("merge를 시작하지 못했습니다")
        conflicted = {p for p in self._git("diff", "--name-only", "--diff-filter=U", cwd=path).out.splitlines() if p}
        if conflicted - set(shared):
            abort("relation replay로 풀 수 없는 충돌 파일이 있습니다: " + ", ".join(sorted(conflicted - set(shared))))
        cli = (["node", "scripts/relation/admission-cli.mjs", "replay", "--checkpoint", checkpoint, "--theirs", sha]
               if checkpoint else
               ["node", "scripts/relation/replay-cli.mjs", "--base", common, "--ours", before, "--theirs", sha,
                *(["--relations-only"] if relations_only else []), *(["--drops-only"] if drops_only else [])])
        res = self.r.run(cli, cwd=path, env=self.env, timeout=timeout)
        try:
            report = json.loads((res.out or "").strip().splitlines()[-1]) if res.ok else None
        except (ValueError, IndexError):
            report = None
        if not isinstance(report, dict) or report.get("ok") is not True:
            abort(f"relation replay 실패(exit {res.code}): {' '.join((res.err or res.out or '').split())[-600:]}")
        self._git("add", "--", *sorted(data_changes(common, before)), cwd=path)
        if self._git("diff", "--name-only", "--diff-filter=U", cwd=path).out.strip():
            abort("relation replay 뒤에도 충돌이 남았습니다")
        if not self._git("commit", "--no-edit", "-q", cwd=path, check=False).ok:
            abort("relation replay merge commit에 실패했습니다")
        if (dirty := self.dirty(path)).strip():
            raise IntegrationBlocked(f"relation replay commit 뒤 worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")
        return self.head(path), report

    def verified_supervisor_integration(self, path: Path, branch: str, base: str,
                                        old_head: str, new_head: str) -> bool:
        """Prove a saved Stage 2 base advanced only through Supervisor-style merges from origin/base.

        The finalization marker is stored separately by Supervisor. This check supplies the Git-side evidence: the
        owned branch's reflog must contain an uninterrupted chain of `git merge <origin/base commit>` fast-forwards
        from the old Repair identity to the saved finalization HEAD. Missing/expired reflog evidence fails closed.
        """
        path = self._owned(path)
        if self.registered(path) != branch or self.head(path) != new_head:
            return False
        if not re.fullmatch(r"[a-f0-9]{40}", old_head or "") or \
                not re.fullmatch(r"[a-f0-9]{40}", new_head or "") or old_head == new_head:
            return False
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", base or ""):
            return False
        if not self._git("merge-base", "--is-ancestor", old_head, new_head, cwd=path, check=False).ok:
            return False

        remote_tip = self._git("rev-parse", "--verify", f"refs/remotes/origin/{base}^{{commit}}",
                               cwd=path, check=False)
        if not remote_tip.ok or not re.fullmatch(r"[a-f0-9]{40}", remote_tip.out.strip()):
            return False
        if not self._git("merge-base", "--is-ancestor", new_head, remote_tip.out.strip(),
                         cwd=path, check=False).ok:
            return False

        reflog = self._git("reflog", "show", "--format=%H%x09%gs", f"refs/heads/{branch}",
                           cwd=path, check=False)
        if not reflog.ok:
            return False
        rows = []
        for line in reversed(reflog.out.splitlines()):  # reflog show is newest first
            result, sep, subject = line.partition("\t")
            if not sep or not re.fullmatch(r"[a-f0-9]{40}", result):
                return False
            rows.append((result, subject))
        if not rows or rows[-1][0] != new_head:
            return False
        try:
            start = next(i for i, row in enumerate(rows) if row[0] == old_head)
        except StopIteration:
            return False
        end = max((i for i, row in enumerate(rows) if row[0] == new_head), default=-1)
        if end <= start:
            return False

        cursor = old_head
        transitions = rows[start + 1:end + 1]
        for result, subject in transitions:
            match = re.fullmatch(r"merge ([a-f0-9]{7,40}): Fast-forward", subject)
            if not match:
                return False
            target = self._git("rev-parse", "--verify", f"{match.group(1)}^{{commit}}",
                               cwd=path, check=False)
            if not target.ok or not re.fullmatch(r"[a-f0-9]{40}", target.out.strip()):
                return False
            target_sha = target.out.strip()
            if result != target_sha or not self._git("merge-base", "--is-ancestor", cursor, target_sha,
                                                      cwd=path, check=False).ok or \
                    not self._git("merge-base", "--is-ancestor", target_sha, remote_tip.out.strip(),
                                  cwd=path, check=False).ok:
                return False
            cursor = result
        return cursor == new_head

    def push_approved_maintainer_integration(self, path: Path, branch: str, pr_head_sha: str,
                                             batch_head_sha: str, merge_sha: str,
                                             protected_paths: set[str], *, recheck=None) -> str:
        """Push only the exact Maintainer merge already integrated into an owned, paused PR worktree.

        The only accepted local history beyond the batch's recorded PR HEAD is either the approved merge commit
        itself (a fast-forward) or one merge commit whose parents are exactly that PR HEAD and the approved merge.
        The owned output paths must be identical across that range. A plain push is used after rechecking the PR,
        remote ref, worktree registration, clean state, and HEAD; no reset, rebase, or force is involved.

        `recheck(expected_sha)` must re-read the exact PR and fail closed if its identity/state changed. A temporary
        mismatch between the old and newly pushed SHA is retryable so a post-push crash or GitHub API lag can recover
        from existing Git and PR evidence without a new state record.
        """
        path = self._owned(Path(path))
        if not isinstance(branch, str) or not branch or any(c.isspace() for c in branch):
            raise IntegrationBlocked("소유 PR 브랜치 이름을 확인할 수 없습니다")
        if not all(re.fullmatch(r"[a-f0-9]{40}", sha or "")
                   for sha in (pr_head_sha, batch_head_sha, merge_sha)):
            raise IntegrationBlocked("PR/배치/승인 수정 SHA를 확인할 수 없습니다")
        if not protected_paths or any(not isinstance(p, str) or not p for p in protected_paths):
            raise IntegrationBlocked("PR의 보호 산출물 경로를 확인할 수 없습니다")

        def check_worktree(expected_head: str) -> None:
            if self.registered(path) != branch:
                raise IntegrationBlocked(f"worktree가 소유 브랜치 {branch!r}로 등록되어 있지 않습니다")
            try:
                self.worktree_gitdir(path)
            except ResourceFenced:
                raise
            except GitError as e:
                raise IntegrationBlocked(str(e)) from e
            current = self.head(path)
            if current != expected_head:
                raise IntegrationBlocked(f"작업 중 local HEAD가 이동했습니다 ({expected_head} / {current})")
            if (dirty := self.dirty(path)).strip():
                raise IntegrationBlocked(f"worktree가 clean 상태가 아닙니다: {dirty.strip()[:400]}")

        local = self.head(path)
        check_worktree(local)
        if not self.contains(path, merge_sha):
            raise IntegrationBlocked("승인된 Maintainer 수정 commit이 local HEAD에 포함되지 않았습니다")
        # An earlier approved integration of this same batch may already be pushed while the batch record still holds the
        # older HEAD (#10779): the PR head is then a descendant of the record and the base of this integration. Protected
        # outputs are still compared against the recorded original.
        recorded_head_sha = batch_head_sha
        if (pr_head_sha != batch_head_sha and self.is_ancestor(batch_head_sha, pr_head_sha, path=path)
                and self.contains(path, pr_head_sha)):
            batch_head_sha = pr_head_sha

        # Do not accept arbitrary local-only commits. `integrate()` makes only these two shapes.
        if local == batch_head_sha:
            allowed = True  # The approved fix was already present on this PR head.
        elif local == merge_sha:
            allowed = self.is_ancestor(batch_head_sha, merge_sha, path=path)
        else:
            parents = self._git("rev-list", "--parents", "-n", "1", local, cwd=path).out.split()
            allowed = parents == [local, batch_head_sha, merge_sha]
        if not allowed:
            raise IntegrationBlocked("local HEAD에 이번 승인 Maintainer 통합 외의 추가 commit이 있습니다")

        diff = self._git("diff", "--name-only", "-z", "--no-renames", recorded_head_sha, local, "--",
                         *sorted(protected_paths), cwd=path)
        changed = {p for p in diff.out.split("\0") if p}
        altered = sorted(changed & protected_paths)
        if altered:
            raise IntegrationBlocked("승인 수정 통합이 PR 보호 산출물을 변경했습니다: " + ", ".join(altered))

        # API and the live ref must both identify either the original PR head or a previously completed push.
        remote = self.remote_head(branch)
        if remote is None:
            raise IntegrationBlocked(f"원격 소유 브랜치 {branch}가 없습니다")
        expected_heads = {batch_head_sha, local}
        if pr_head_sha not in expected_heads or remote not in expected_heads:
            raise IntegrationBlocked(f"PR 또는 원격 브랜치가 승인된 통합과 다른 HEAD로 이동했습니다 "
                                     f"(PR {pr_head_sha} / remote {remote} / local {local})")
        if remote != pr_head_sha:
            # One side may still be reflecting the previous SHA after a successful push.
            raise GitTransient(f"PR API와 원격 브랜치의 SHA가 일시적으로 다릅니다 ({pr_head_sha} / {remote})")

        if local == pr_head_sha:
            if recheck is not None:
                recheck(local)
            check_worktree(local)
            if self.remote_head(branch) != local:
                raise IntegrationBlocked("확인 중 원격 소유 브랜치가 이동했습니다")
            return local  # Idempotent recovery after a push that completed before release was recorded.

        # At this point PR and remote are exactly the original branch head, and only the approved integration is ahead.
        if recheck is not None:
            recheck(batch_head_sha)
        check_worktree(local)
        if self.remote_head(branch) != batch_head_sha:
            raise IntegrationBlocked("push 직전에 원격 소유 브랜치가 이동했습니다")
        try:
            self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=path, timeout=600, net=True)
        except GitTransient:
            raise
        except GitError as e:
            # A rejected non-fast-forward push is a moved branch, not a retry opportunity to overwrite it.
            raise IntegrationBlocked(f"일반 push가 거부되어 배치를 보류합니다: {e}") from e

        pushed = self.remote_head(branch)
        if pushed != local:
            if pushed == batch_head_sha:
                raise GitTransient(f"push 결과 원격 SHA 반영을 아직 확인하지 못했습니다 ({local} / {pushed})")
            raise IntegrationBlocked(f"push 후 원격 소유 브랜치가 local HEAD와 다릅니다 ({local} / {pushed})")
        if recheck is not None:
            recheck(local)
        check_worktree(local)
        if self.remote_head(branch) != local:
            raise IntegrationBlocked("push 확인 중 원격 소유 브랜치가 다시 이동했습니다")
        return local

    # ---- Stage 2 verification on the latest master (Issue #1684) -------------------------------------------------
    VERIFY_DIR = "s2-verify"   # War Room's own detached checkout; it holds no work, only the exact commit being verified

    def contains_on_base(self, sha: str, base: str) -> bool:
        """True iff commit `sha` is on (an ancestor of) the fetched origin/<base>."""
        return self._git("merge-base", "--is-ancestor", sha, f"origin/{base}", check=False).ok

    def _verify_checkout(self, sha: str) -> Path:
        """The detached verification worktree at exactly `sha` (created once, then only moved between master commits)."""
        path = self.worktrees_dir / self.VERIFY_DIR
        with self.repo_lock:
            if not path.exists():
                self.worktrees_dir.mkdir(parents=True, exist_ok=True)
                self._git("worktree", "add", "--detach", str(path), sha)
                return path
        if self.registered(path) != "":   # detached = registered with no branch; anything else is not ours to move
            raise GitError(f"Stage 2 검증 worktree가 War Room의 분리된 체크아웃으로 등록되어 있지 않습니다: {path}")
        else:
            self._git("checkout", "--detach", "--force", sha, cwd=path)
            self._git("clean", "-fdq", cwd=path)
        return path

    def stage2_chunk_view(self, worktree: Path, shard: str, batch: str, part: str, *, prepare: bool,
                          timeout: int = 900) -> None:
        """Deterministic chunk I/O before a Stage 2 chunk run, so the AI only reads one compact view and judges it.

        Prepares a missing Part checkpoint, then renders its pending (or next) primary chunk to
        `.warroom-scratch/active-chunk.txt`. `read-chunk` re-renders an already pending chunk unchanged.
        """
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        steps = [["read-chunk", "--checkpoint", checkpoint, "--format", "compact",
                  "--out", ".warroom-scratch/active-chunk.txt"]]
        if prepare:
            steps.insert(0, ["prepare", "--shard", shard, "--batch", batch, "--part", part, "--checkpoint", checkpoint])
        for args in steps:
            res = self.r.run(["node", "scripts/relation/admission-cli.mjs", *args], cwd=worktree, env=self.env,
                             timeout=timeout)
            if not res.ok:
                tail = " ".join((res.err or res.out).split())[-300:]
                raise GitError(f"admission-cli {args[0]} 실패: {tail}")

    def stage2_save_chunk(self, worktree: Path, shard: str, batch: str, part: str, timeout: int = 900,
                          supervisor_fallback: dict | None = None,
                          supervisor_state_dir: Path | None = None) -> tuple[bool, str]:
        """Run the existing `admission-cli save-chunk --format compact` on the Supervisor-written decision file.
        A technical Drop is possible only with Supervisor-supplied, candidate-bound evidence in protected state.
        (ok, output): on rejection the CLI's complete error list, with the checkpoint unchanged."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        args = ["node", "scripts/relation/admission-cli.mjs", "save-chunk", "--checkpoint", checkpoint,
                "--in", ".warroom-scratch/decisions.txt", "--format", "compact"]
        return self._admission_save(args, worktree, timeout, supervisor_fallback, supervisor_state_dir)

    def _admission_save(self, args: list[str], worktree: Path, timeout: int, supervisor_fallback: dict | None,
                        supervisor_state_dir: Path | None) -> tuple[bool, str]:
        """Run an official save command; the technical-fallback evidence file is rewritten into the Supervisor's
        protected directory just for this call and removed afterwards."""
        fallback_path = None
        temporary = None
        if supervisor_fallback is not None:
            if supervisor_state_dir is None:
                raise ValueError("Supervisor fallback requires its protected state directory")
            fallback_path = Path(supervisor_state_dir) / "s2-technical-fallback.json"
            fallback_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = fallback_path.with_suffix(".json.tmp")
        try:
            if fallback_path is not None:
                temporary.write_text(json.dumps(supervisor_fallback, ensure_ascii=False,
                                                 separators=(",", ":")) + "\n", "utf-8")
                temporary.replace(fallback_path)
                args = [*args, "--supervisor-fallback"]
            res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
            return res.ok, (res.err or res.out).strip()
        finally:
            if fallback_path is not None:
                fallback_path.unlink(missing_ok=True)
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    # ---- parallel primary tasks (#3047): thin wrappers over the Admission task API ----
    def _admission_json(self, args: list[str], worktree: Path, what: str, timeout: int) -> dict:
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", *args], cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli {what} 실패: {' '.join((res.err or res.out).split())[-300:]}")
        try:
            out = json.loads(res.out.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise GitError(f"admission-cli {what}가 JSON 결과를 출력하지 않았습니다: {error}") from error
        if not isinstance(out, dict):
            raise GitError(f"admission-cli {what}가 올바르지 않은 결과를 출력했습니다")
        return out

    def stage2_prepare(self, worktree: Path, shard: str, batch: str, part: str, timeout: int = 900) -> None:
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "prepare", "--shard", shard, "--batch", batch,
                          "--part", part, "--checkpoint", checkpoint], cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli prepare 실패: {' '.join((res.err or res.out).split())[-300:]}")

    def stage2_plan_chunks(self, worktree: Path, shard: str, batch: str, part: str, target: int, plan: str,
                           timeout: int = 900) -> dict:
        """Write (or reuse) the Part's fixed task plan; the checkpoint itself is not changed."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        return self._admission_json(["plan-chunks", "--checkpoint", checkpoint, "--target", str(target), "--out", plan],
                                    worktree, "plan-chunks", timeout)

    def stage2_task_view(self, worktree: Path, shard: str, batch: str, part: str, plan: str, task: str, out: str,
                         timeout: int = 900, only: list[str] | None = None) -> dict:
        """Render one task's complete compact view to `out`; returns task/chunk_id/candidate_count/view_sha256.
        `only` renders the correction view of just those `c<n>` (full-view aliases); its hash never binds a save."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        return self._admission_json(["read-chunk", "--checkpoint", checkpoint, "--task", plan, task,
                                     *(["--only", ",".join(only)] if only else []), "--format",
                                     "compact", "--out", out], worktree, "read-chunk --task", timeout)

    def stage2_save_task(self, worktree: Path, shard: str, batch: str, part: str, plan: str, task: str,
                         decisions: str, view_sha256: str, timeout: int = 900, supervisor_fallback: dict | None = None,
                         supervisor_state_dir: Path | None = None) -> tuple[bool, str]:
        """Official `save-chunk --task` bound to the view the task was launched with. (ok, output) like save_chunk;
        an already saved identical result is a success the CLI reports as `already_saved`."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        args = ["node", "scripts/relation/admission-cli.mjs", "save-chunk", "--checkpoint", checkpoint, "--task", plan,
                task, "--in", decisions, "--expect-view-sha256", view_sha256]
        return self._admission_save(args, worktree, timeout, supervisor_fallback, supervisor_state_dir)

    def stage2_close_plan(self, worktree: Path, shard: str, batch: str, part: str, plan: str,
                          timeout: int = 900) -> None:
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "close-plan", "--checkpoint", checkpoint,
                          "--plan", plan], cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli close-plan 실패: {' '.join((res.err or res.out).split())[-300:]}")

    def stage2_optional_view(self, worktree: Path, shard: str, batch: str, part: str, timeout: int = 900) -> str:
        """Read every optional-link page without touching the checkpoint; return the complete compact view."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        out = ".warroom-scratch/active-links.raw.txt"
        page_size = 40
        while True:
            pages, total_pages, digest, page = [], 1, None, 1
            retry_smaller = False
            while page <= total_pages:
                args = ["node", "scripts/relation/admission-cli.mjs", "read-chunk", "--checkpoint", checkpoint,
                        "--optional", "--format", "compact", "--page", str(page), "--page-size", str(page_size),
                        "--out", out]
                res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
                if not res.ok:
                    detail = " ".join((res.err or res.out).split())[-300:]
                    if "page exceeds its output limit" in detail and page_size > 1:
                        page_size = max(1, page_size // 2)
                        retry_smaller = True
                        break
                    raise GitError(f"admission-cli optional read 실패: {detail}")
                try:
                    text = (Path(worktree) / out).read_text("utf-8")
                except OSError as e:
                    raise GitError(f"optional-link view를 읽을 수 없습니다: {e}") from e
                header = next((line for line in text.splitlines() if line.startswith("links @")), "")
                found_digest = header.removeprefix("links @") if header.startswith("links @") else None
                match = re.search(r"page (\d+)/(\d+)", text)
                found_total = int(match.group(2)) if match else 1
                if found_digest is None or (digest is not None and found_digest != digest):
                    raise GitError("optional-link pages do not share one valid digest")
                if page > 1 and found_total != total_pages:
                    raise GitError("optional-link page count changed during read")
                digest, total_pages = found_digest, found_total
                pages.append(text)
                page += 1
            if not retry_smaller:
                return "".join(pages)
            # The first page exceeded the output bound; restart with a smaller page size.
            if page_size == 1:
                raise GitError("optional-link page exceeds its output limit at --page-size 1")

    def stage2_inspect(self, worktree: Path, shard: str, batch: str, part: str, sense_ids: list[str],
                       timeout: int = 900, selection_path: str | None = None) -> str:
        """Read bounded compact inspect pages for review context, never changing the checkpoint."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        out = ".warroom-scratch/s2-fix-inspect.raw.txt"
        page_size = 40
        while True:
            pages, total_pages, digest, page = [], 1, None, 1
            retry_smaller = False
            while page <= total_pages:
                args = ["node", "scripts/relation/admission-cli.mjs", "inspect", "--checkpoint", checkpoint,
                        "--source-sense-id", ",".join(sense_ids), "--format", "compact", "--page", str(page),
                        "--page-size", str(page_size), "--out", out]
                if selection_path is not None:
                    args.extend(["--select", selection_path])
                res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
                if not res.ok:
                    detail = " ".join((res.err or res.out).split())[-300:]
                    if "output limit and cannot be partitioned" in detail:
                        raise InspectContextFailure(f"inspect cwd={worktree} argv={args!r} exit={res.code}: {detail}")
                    if "page exceeds its output limit" in detail and page_size > 1:
                        page_size = max(1, page_size // 2)
                        retry_smaller = True
                        break
                    raise GitError(f"admission-cli inspect 실패: {detail}")
                try:
                    text = (Path(worktree) / out).read_text("utf-8")
                except OSError as e:
                    raise GitError(f"Stage 2 inspect page를 읽을 수 없습니다: {e}") from e
                lines = text.splitlines()
                header = lines[0] if lines else ""
                match_digest = re.search(r" @([a-f0-9]{64})$", header)
                match = re.search(r"page (\d+)/(\d+)", text)
                found_total = int(match.group(2)) if match else 1
                if not match_digest or (digest is not None and match_digest.group(1) != digest):
                    raise GitError("inspect pages do not share one valid digest")
                if page > 1 and found_total != total_pages:
                    raise GitError("inspect page count changed during read")
                digest, total_pages = match_digest.group(1), found_total
                pages.append(text)
                page += 1
            if not retry_smaller:
                return "".join(pages)
            if page_size == 1:
                raise GitError("inspect page exceeds its output limit at --page-size 1")

    def stage2_complete_optional(self, worktree: Path, shard: str, batch: str, part: str, timeout: int = 900) -> None:
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "complete-optional", "--checkpoint", checkpoint],
                         cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli complete-optional 실패: {' '.join((res.err or res.out).split())[-300:]}")

    def stage2_save_optional(self, worktree: Path, shard: str, batch: str, part: str,
                             timeout: int = 900) -> tuple[bool, str]:
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "save-optional", "--checkpoint", checkpoint,
                          "--in", ".warroom-scratch/optional-decisions.txt"], cwd=worktree, env=self.env,
                         timeout=timeout)
        return res.ok, (res.err or res.out).strip()

    def stage2_merge(self, worktree: Path, shard: str, batch: str, part: str, timeout: int = 900) -> None:
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "merge", "--checkpoint", checkpoint],
                         cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli merge 실패: {' '.join((res.err or res.out).split())[-300:]}")

    def stage2_prepare_merge(self, worktree: Path, shard: str, batch: str, part: str,
                             relation_diff: tuple[str, str] | None = None, *, refresh: bool = False,
                             timeout: int = 900) -> None:
        """Capture or validate the trusted premerge snapshot and data-diff evidence before preflight."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        args = ["node", "scripts/relation/admission-cli.mjs", "prepare-merge", "--checkpoint", checkpoint, "--json"]
        if relation_diff is not None:
            args.extend(["--diff-from", relation_diff[0], "--diff-to", relation_diff[1]])
        if refresh:
            args.append("--refresh")
        res = self.r.run(args,
                         cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli prepare-merge 실패: {' '.join((res.err or res.out).split())[-300:]}")
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise GitError("admission-cli prepare-merge exited 0 without JSON output")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise GitError("admission-cli prepare-merge exited 0 without {ok:true}")

    def stage2_reconcile(self, worktree: Path, shard: str, diff_from: str, diff_to: str, *, batch: str | None = None,
                         part: str | None = None, dry_run: bool = False, timeout: int = 900) -> dict:
        args = ["node", "scripts/relation/admission-cli.mjs", "reconcile", "--shard", shard]
        if batch is not None:
            args.extend(["--batch", batch])
        if part is not None:
            args.extend(["--part", part])
        args.extend(["--diff-from", diff_from, "--diff-to", diff_to])
        if dry_run:
            args.append("--dry-run")
        args.append("--json")
        res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            raise GitError(f"admission-cli reconcile 실패: {' '.join((res.err or res.out).split())[-500:]}")
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise GitError("admission-cli reconcile exited 0 without JSON output")
        if (not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("ok") is not True
                or payload.get("shard") != shard or type(payload.get("added")) is not int or payload["added"] < 0):
            raise GitError("admission-cli reconcile returned an invalid report")
        if payload.get("dry_run") is not dry_run:
            raise GitError("admission-cli reconcile dry-run state did not match the request")
        return payload

    @_locked("verify_lock")
    def stage2_reconcile_latest(self, sha: str, shard: str, diff_from: str, diff_to: str, *, batch: str,
                                part: str, timeout: int = 900) -> dict:
        """Read-only reconciliation preview on the exact detached master commit."""
        return self.stage2_reconcile(self._verify_checkout(sha), shard, diff_from, diff_to,
                                     batch=batch, part=part, dry_run=True, timeout=timeout)

    def stage2_preflight(self, worktree: Path, shard: str, batch: str, part: str,
                         timeout: int = 900) -> dict:
        """Read-only, paged pre-merge diagnostics from the same Admission materializer used by `merge`."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        limit, offset = 20, 0
        first = None
        problems = []
        while True:
            args = ["node", "scripts/relation/admission-cli.mjs", "preflight", "--checkpoint", checkpoint,
                    "--json", "--limit", str(limit), "--offset", str(offset)]
            res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
            output = (res.out or "").strip()
            if not res.ok and "preflight page exceeds its output limit" in (res.err or output) and limit > 1:
                limit = max(1, limit // 2)
                continue
            if not res.ok and "preflight page exceeds its output limit" in (res.err or output) and limit == 1:
                report_path = Path(worktree) / ".warroom-scratch" / "s2-preflight-page.json"
                report_path.unlink(missing_ok=True)
                res = self.r.run(args + ["--out", ".warroom-scratch/s2-preflight-page.json"],
                                 cwd=worktree, env=self.env, timeout=timeout)
                try:
                    output = report_path.read_text("utf-8") if res.code in (0, 2) else ""
                except OSError:
                    output = ""
                finally:
                    report_path.unlink(missing_ok=True)
            try:
                payload = json.loads(output.splitlines()[-1])
            except (ValueError, IndexError):
                raise GitError(f"admission-cli preflight 실패: {' '.join((res.err or res.out).split())[-300:]}")
            if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("problems"), list):
                raise GitError("admission-cli preflight returned an invalid report")
            if payload.get("offset") != offset or payload.get("limit") != limit:
                raise GitError("admission-cli preflight returned a page for a different cursor")
            expected_next = offset + len(payload["problems"])
            next_offset = payload.get("next_offset")
            if (next_offset is not None and (not isinstance(next_offset, int) or next_offset != expected_next
                                             or expected_next <= offset)) \
                    or (next_offset is None and expected_next < payload.get("total", 0)):
                raise GitError("admission-cli preflight returned an inconsistent page boundary")
            if first is None:
                stable_keys = ("version", "type_tier_policy", "ok", "repairable", "shard", "batch", "part", "fingerprint", "total",
                               "candidate_total", "coverage", "unclassified")
                first = {key: payload.get(key) for key in stable_keys}
                first.update(limit=limit)
            elif any(payload.get(key) != value for key, value in first.items() if key != "limit"):
                raise GitError("admission-cli preflight pages changed identity or fingerprint during read")
            problems.extend(payload["problems"])
            if next_offset is None:
                break
            offset = next_offset
        first["problems"] = problems
        if len(problems) != first.get("total"):
            raise GitError("admission-cli preflight page set is incomplete")
        return first

    def stage2_amend(self, worktree: Path, shard: str, batch: str, part: str, rel_input: str, *, timeout: int = 900) -> dict:
        """Run the official Part `amend` on `rel_input` and return its JSON receipt (#6555).

        An input refusal is `Stage2AmendRejected` with the CLI's message; any other failure (lock, drift, recovery
        state, I/O, crash) is `GitError`. The receipt's `outputs` are the exact file states the amend established."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "amend", "--checkpoint", checkpoint, "--in", rel_input],
                         cwd=worktree, env=self.env, timeout=timeout)
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            payload = None
        if not res.ok:
            if res.code == 2 and isinstance(payload, dict) and payload.get("ok") is False and payload.get("family") == "input":
                raise Stage2AmendRejected(" ".join(str(payload.get("error") or "").split())[-1500:] or "amend input refused")
            detail = "\n".join(line for line in (res.err or res.out or "").splitlines() if not line.startswith("amend_timing "))
            raise GitError(f"admission-cli amend 실패(exit {res.code}): {' '.join(detail.split())[-1500:]}")
        if not isinstance(payload, dict) or payload.get("amended") is not True or not isinstance(payload.get("outputs"), dict):
            raise GitError("admission-cli amend exited 0 without an {amended:true, outputs} receipt")
        payload["timing"] = next((line for line in (res.err or "").splitlines() if line.startswith("amend_timing ")), "")
        return payload

    def refine_decisions(self, worktree: Path, cli: str, shard: str, base: str, senses=None, *, timeout: int = 900) -> dict:
        """A refinement PR's decisions recovered from base..HEAD by its Stage CLI (read-only), optionally with every
        base row of `senses`."""
        args = ["node", cli, "decisions", "--shard", shard, "--base", base]
        if senses:
            args += ["--senses", ",".join(sorted(senses))]
        res = self.r.run(args, cwd=worktree, env=self.env, timeout=timeout)
        try:
            payload = json.loads(res.out or "")
        except ValueError:
            payload = None
        if not res.ok or not isinstance(payload, dict) or not isinstance(payload.get("decisions"), list):
            raise GitError(f"{cli} decisions 실패(exit {res.code}): {' '.join((res.err or res.out or '').split())[-1500:]}")
        return payload

    def refine_amend(self, worktree: Path, cli: str, shard: str, base: str, rel_input: str, *, timeout: int = 900) -> dict:
        """Rebuild a refinement PR from `base` with its Stage CLI `amend` and return the receipt (#6555).

        A delta refusal is `RefineAmendRejected`; any other failure is `GitError`. The receipt's `outputs` are the
        sha256 (or null for an absent file) of each shard file the amend established."""
        res = self.r.run(["node", cli, "amend", "--shard", shard, "--base", base, "--in", rel_input],
                         cwd=worktree, env=self.env, timeout=timeout)
        out = (res.out or "").strip()
        if not res.ok:
            try:
                payload = json.loads(out.splitlines()[-1])
            except (ValueError, IndexError):
                payload = None
            if res.code == 2 and isinstance(payload, dict) and payload.get("ok") is False and payload.get("family") == "input":
                raise RefineAmendRejected(" ".join(str(payload.get("error") or "").split())[-1500:] or "amend input refused")
            raise GitError(f"{cli} amend 실패(exit {res.code}): {' '.join((res.err or out).split())[-1500:]}")
        try:
            payload = json.loads(out)
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or payload.get("status") not in ("applied", "already-applied") \
                or not isinstance(payload.get("outputs"), dict):
            raise GitError(f"{cli} amend exited 0 without an {{status, outputs}} receipt")
        return payload

    def stage2_repair(self, worktree: Path, shard: str, batch: str, part: str, repair: dict,
                      timeout: int = 900, *, check: bool = False) -> dict:
        """Check (`--check`, read-only) or apply a persisted, source-bound answer through the official Admission CLI.

        Exit 2 with a valid `ok:false` JSON line is a candidate-local result and is returned as-is; every other
        failure is a global error. Diagnostic text is never parsed."""
        checkpoint = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        input_path = Path(worktree) / ".warroom-scratch" / ("s2-repair-check-input.json" if check else "s2-repair-input.json")
        input_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = input_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(repair, ensure_ascii=False, separators=(",", ":")) + "\n", "utf-8")
        temporary.replace(input_path)
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "repair", "--checkpoint", checkpoint,
                          "--in", f".warroom-scratch/{input_path.name}", "--json", *(["--check"] if check else [])],
                         cwd=worktree, env=self.env, timeout=timeout)
        try:
            payload = json.loads((res.out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            payload = None
        if res.code == 2 and isinstance(payload, dict) and payload.get("ok") is False \
                and isinstance(payload.get("invalid_candidates"), list):
            return payload
        if not res.ok:
            raise GitError(f"admission-cli repair 실패: {' '.join((res.err or res.out).split())[-500:]}")
        if payload is None:
            raise GitError("admission-cli repair exited 0 without a valid JSON receipt")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise GitError("admission-cli repair exited 0 without {ok:true}")
        return payload

    def _verify_stage2_part(self, worktree: Path, shard: str, batch: str, part: str,
                            *, checkpoint: bool, timeout: int) -> tuple[bool, str, dict | None]:
        """Run the Part verify; demand success JSON and return its `counts` (None if the CLI reported none)."""
        checkpoint_path = f".warroom-scratch/relation-admission-{shard}-{batch}-{part}.json"
        args = ["--shard", shard, "--batch", batch, "--part", part]
        if checkpoint:
            args.extend(["--checkpoint", checkpoint_path])
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "verify", *args, "--json"],
                         cwd=worktree, env=self.env, timeout=timeout)
        if not res.ok:
            # Accounting/row failures carry their actionable details in stdout JSON;
            # the timing-only stderr must not mask that existing diagnostic.
            detail = res.err or res.out
            if res.code == 2:
                try:
                    failure = json.loads(res.out.strip().splitlines()[-1])
                    if isinstance(failure, dict) and failure.get("ok") is False:
                        detail = res.out
                except (ValueError, IndexError):
                    pass
            return False, " ".join(detail.split())[-300:], None
        try:
            payload = json.loads(res.out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return False, "verify exited 0 without valid JSON success output", None
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return False, "verify exited 0 without {ok:true}", None
        counts = payload.get("counts")
        timing = next((line for line in (res.err or "").splitlines() if line.startswith("verify_timing ")), "")
        return True, timing if checkpoint else "", counts if isinstance(counts, dict) else None

    def verify_stage2_local(self, worktree: Path, shard: str, batch: str, part: str,
                            *, checkpoint: bool, timeout: int = 900) -> tuple[bool, str]:
        """Verify the exact local Part, optionally requiring its private checkpoint evidence; demand success JSON."""
        ok, detail, _counts = self._verify_stage2_part(worktree, shard, batch, part, checkpoint=checkpoint, timeout=timeout)
        return ok, detail

    def verify_stage2_exact(self, sha: str, shard: str, batch: str, part: str, timeout: int = 900) -> tuple[bool, str]:
        """Verify the exact PR commit in War Room's detached checkout, without its private checkpoint."""
        ok, detail, _counts = self.verify_stage2_exact_counts(sha, shard, batch, part, timeout=timeout)
        return ok, detail

    @_locked("verify_lock")
    def verify_stage2_exact_counts(self, sha: str, shard: str, batch: str, part: str,
                                   timeout: int = 900) -> tuple[bool, str, dict | None]:
        """Like `verify_stage2_exact`, also returning the Part-scoped accounting counts of that exact commit."""
        path = self._verify_checkout(sha)
        return self._verify_stage2_part(path, shard, batch, part, checkpoint=False, timeout=timeout)

    def row_delta(self, base: str, head: str, shard: str) -> dict:
        """New Relation / Drop rows that `head` adds to the shard files relative to `base`.

        Rows are compared as exact JSONL lines, so a row that exists at `base` is never new and the shard's cumulative
        file size is never used. Editorial Drops (x/e) and technical fallbacks (f) stay separate. A file absent at a
        revision has no rows.
        """
        def rows(rev: str, rel: str) -> set[str]:
            res = self._git("show", f"{rev}:{rel}", check=False)
            return {line for line in res.out.splitlines() if line.strip()} if res.ok else set()

        relation = f"data/relations/relation-{shard}.jsonl"
        drop = f"data/relation-drops/drop-{shard}.jsonl"
        new_drops = rows(head, drop) - rows(base, drop)
        parsed_drops = [json.loads(line) for line in new_drops]
        failure_candidates = sorted(
            ({"record_id": row["id"], "sense_id": row["sid"], "candidate": row["cd"]}
             for row in parsed_drops if row.get("by") == "f"),
            key=lambda row: (row["record_id"], row["sense_id"], row["candidate"]),
        )
        return {"relations": len(rows(head, relation) - rows(base, relation)),
                "drops": sum(1 for row in parsed_drops if row.get("by") in ("x", "e")),
                "automation_failure_candidates": failure_candidates}

    def row_count(self, rev: str, rel: str) -> int | None:
        """Number of JSONL rows of `rel` at `rev`; None if the file is not there."""
        res = self._git("show", f"{rev}:{rel}", check=False)
        return sum(1 for line in res.out.splitlines() if line.strip()) if res.ok else None

    @_locked("verify_lock")
    def verify_stage2(self, sha: str, kind: str, shard: str, batch: str | None, part: str | None,
                      timeout: int = 900) -> tuple[bool, str]:
        """Run the exact `admission-cli verify` for a Part / Batch / shard on commit `sha` (the latest master)."""
        args = ["--shard", shard] + (["--batch", batch] if batch else []) + (["--part", part] if part else [])
        if kind not in ("part", "batch", "shard") or (kind == "part") != bool(part) or (kind != "shard") != bool(batch):
            raise GitError(f"잘못된 Stage 2 verify 범위: {kind} {shard} {batch} {part}")
        path = self._verify_checkout(sha)
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "verify", *args], cwd=path, env=self.env,
                         timeout=timeout)
        tail = " ".join((res.err or res.out).split())[-300:]
        return res.ok, tail

    @_locked("verify_lock")
    def plan_s3_collision(self, sha: str, shard: str, source: str, merged: str, timeout: int = 900) -> tuple[str, dict]:
        """Plan on the shared verification checkout while excluding every other checkout/verify user."""
        if not all(re.fullmatch(r"[a-f0-9]{40}", value or "") for value in (sha, source, merged)) \
                or not re.fullmatch(r"\d{3}", shard or ""):
            raise GitError("invalid S3 collision plan identity")
        checkout = self._verify_checkout(sha)
        base = self.merge_base(checkout, source, f"{merged}^1")
        result = self.r.run(["node", "scripts/relation/s3-merged-collision.mjs", shard, base, source, merged, "--plan"],
                            cwd=checkout, env=self.env, timeout=timeout)
        if not result.ok:
            raise GitError(f"collision plan failed: {(result.err or result.out).strip()[-300:]}")
        try:
            payload = json.loads(result.out.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise GitError("collision plan did not return JSON") from error
        return base, payload

    @_locked("verify_lock")
    def verify_refine_outcome(self, sha: str, cli: str, shard: str, base: str, timeout: int = 1800,
                              judgments: Path | None = None) -> VerifyOutcome:
        """A cross-shard refinement PR (#9928): its Stage CLI `verify` runs the official whole-shard admission verify over
        every shard its base..`sha` edits affect, in one run, on the exact commit. Same failure contract as
        `verify_stage2_outcome`."""
        if not re.fullmatch(r"\d{3}", shard or "") or not re.fullmatch(r"[a-f0-9]{40}", base or ""):
            raise GitError(f"잘못된 정제 verify 범위: {shard} {base}")
        path = self._verify_checkout(sha)
        # D1 (#10171): the verify checkout has no scratch; the kept judgments are read from the batch worktree.
        extra = ["--judgments", str(self._owned(judgments))] if judgments is not None else []
        res = self.r.run(["node", cli, "verify", "--shard", shard, "--base", base, *extra], cwd=path, env=self.env,
                         timeout=timeout)
        if res.ok:
            return VerifyOutcome(True, "", code=res.code)
        failure = parse_verify_failure(res.code, res.out)
        if failure:
            tail = f"{failure['family']} {failure['total']}건: {' '.join(failure['errors'][0].split())[:200]}"
        else:
            tail = " ".join((res.err or res.out).split())[-1200:]
        return VerifyOutcome(False, tail, failure, res.code)

    @_locked("verify_lock")
    def verify_stage2_outcome(self, sha: str, kind: str, shard: str, batch: str | None, part: str | None,
                              timeout: int = 900) -> VerifyOutcome:
        """Like `verify_stage2` for a Batch / shard, but with `--json` so a deterministic failure is classifiable.

        Only exit 2 with a complete valid JSON line fills `failure`; exit 1/124/127, broken JSON, a schema mismatch or
        any other result is an unclassified failure. A checkout/fetch GitError/GitTransient propagates as before.
        """
        args = ["--shard", shard] + (["--batch", batch] if batch else []) + (["--part", part] if part else [])
        if kind not in ("part", "batch", "shard") or (kind == "part") != bool(part) or (kind != "shard") != bool(batch):
            raise GitError(f"잘못된 Stage 2 verify 범위: {kind} {shard} {batch} {part}")
        path = self._verify_checkout(sha)
        res = self.r.run(["node", "scripts/relation/admission-cli.mjs", "verify", *args, "--json"], cwd=path,
                         env=self.env, timeout=timeout)
        if res.ok:
            return VerifyOutcome(True, "", code=res.code)
        failure = parse_verify_failure(res.code, res.out)
        if failure:
            tail = f"{failure['family']} {failure['total']}건: {' '.join(failure['errors'][0].split())[:200]}"
        else:
            tail = " ".join((res.err or res.out).split())[-1200:]
        return VerifyOutcome(False, tail, failure, res.code)
