from __future__ import annotations

import hashlib
import itertools
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from warroom import control
from warroom.adapters import AgentAdapter, Handle
from warroom.config import DEFAULTS, Paths
from warroom.gitops import (CleanupBlocked, FastForwardBlocked, FastForwardRace, GitError, GitTransient,
                            IntegrationBlocked)

from warroom.store import Store
from warroom.supervisor import Supervisor

import json

HEAD1, HEAD2 = "a" * 40, "b" * 40


class FakeAdapter(AgentAdapter):
    """Scripted AI: each launch consumes the next planned outcome."""

    def __init__(self):
        self.launches: list[dict] = []
        self.plan: list[dict] = []   # {code, log, session, on_finish(callable)}
        self.running: dict[int, dict] = {}
        self._pid = itertools.count(1000)

    def _go(self, kind, cwd, log, ex, **kw):
        pid = next(self._pid)
        self.launches.append({"kind": kind, "cwd": str(cwd), "pid": pid, **kw})
        self.running[pid] = (self.plan.pop(0) if self.plan else {"code": 0}) | {"log": Path(log), "ex": Path(ex)}
        if self.running[pid].get("session"):  # a real run prints its session id early
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            Path(log).write_text(json.dumps({"sessionID": self.running[pid]["session"]}) + "\n")
        return Handle(pid, Path(ex), Path(log))

    def read_pid(self, exit_file):
        return next((pid for pid, r in self.running.items() if r.get("ex") == Path(exit_file)), None)

    def start(self, prompt, cwd, env, run, title, log_file, exit_file, **extra):
        return self._go("start", cwd, log_file, exit_file, prompt=prompt, model=run.model, effort=run.effort, extra=extra,
                        permission_profile=run.permission_profile, fast=run.fast,
                        stage2_chunk_git=env.get("WARROOM_STAGE2_CHUNK"),
                        answer_only=env.get("WARROOM_ANSWER_ONLY"),
                        git_shim=env.get("WARROOM_GIT_SHIM"),
                        real_git=env.get("WARROOM_REAL_GIT"),
                        git_sandbox_paths=env.get("WARROOM_GIT_EXECUTABLES"),
                        worker_path=env.get("PATH"))

    def resume(self, session_id, prompt, cwd, env, run, log_file, exit_file, **extra):
        return self._go("resume", cwd, log_file, exit_file, prompt=prompt, model=run.model, effort=run.effort, extra=extra,
                        permission_profile=run.permission_profile, fast=run.fast,
                        session=session_id,
                        stage2_chunk_git=env.get("WARROOM_STAGE2_CHUNK"),
                        answer_only=env.get("WARROOM_ANSWER_ONLY"),
                        git_shim=env.get("WARROOM_GIT_SHIM"),
                        real_git=env.get("WARROOM_REAL_GIT"),
                        git_sandbox_paths=env.get("WARROOM_GIT_EXECUTABLES"),
                        worker_path=env.get("PATH"))

    def preflight(self, runner, env, runs):
        return None

    def finish(self, pid):
        """Simulate the AI process ending (writes log + exit file, runs side effects)."""
        r = self.running.pop(pid)
        r["log"].parent.mkdir(parents=True, exist_ok=True)
        r["log"].write_text((json.dumps({"sessionID": r["session"]}) + "\n" if r.get("session") else "") + r.get("text", ""))
        r["ex"].write_text(str(r["code"]))
        if r.get("effect"):
            r["effect"]()

    def alive(self, pid):
        return pid in self.running

    def stop(self, pid):
        self.running.pop(pid, None)

    def session_id(self, log_file):
        try:
            for line in Path(log_file).read_text().splitlines():
                try:
                    return json.loads(line)["sessionID"]
                except (ValueError, KeyError):
                    continue
        except OSError:
            pass
        return None

    def exit_code(self, exit_file):
        try:
            return int(Path(exit_file).read_text())
        except (OSError, ValueError):
            return None


class FakeGit:
    def __init__(self, wt_root: Path):
        self.wt_root = wt_root
        self.created, self.removed = [], []
        self.dirty_text, self.local_head, self.block = "", HEAD1, None
        self.gitdir_error = ""
        self.push_error, self.remote_deleted, self.discarded = "", [], []
        self.reg: dict[str, str] = {}
        self.remote: dict[str, str | Exception | None] = {}   # branch -> origin SHA, None (absent) or an error to raise
        self.integrated: list[tuple[str, str]] = []           # (worktree, sha) of every shared fix merged in
        self.integration_proof_calls: list[tuple[str, str, str, str, str]] = []
        self.maintainer_sync_calls: list[tuple] = []
        self.maintainer_pushes: list[tuple[str, str, str]] = []
        self.maintainer_sync_error: Exception | None = None
        self.maintainer_changed_paths: set[str] = set()
        self.maintainer_after_push = None
        self.ancestor_pairs: set[tuple[str, str]] = set()
        self.commit_ranges: set[tuple[str, str, str]] = set()
        self.integrate_updates_head = False
        self.integrate_error: Exception | None = None         # raised by integrate (IntegrationBlocked / GitError)
        self.changed: dict[str, list[str]] = {}               # merge sha -> files the merged PR changed
        self.verify_error: Exception | None = None
        self.changed_between_paths: list[str] = []            # what differs between two master commits
        self.base_sha = "m" * 40                              # origin/<base> as fetch_base reports it
        self.on_base = True                                   # is a merge commit already on origin/<base>
        self.finalize_output_paths: list[str] | None = None
        self.finalize_error: Exception | None = None
        self.row_counts = {}
        self.commit_parent_sha: str | None = None
        self.commit_message: str | None = None
        self.fast_forward_calls: list[tuple[str, str, str, set[str]]] = []
        self.fast_forward_ancestors: set[tuple[str, str]] = {(HEAD1, HEAD2)}
        self.fast_forward_changed_paths: list[str] = []
        self.fast_forward_recheck_effect = None
        self.commit_empty_allowed: list[bool] = []
        self.refine_amend_results: list = []                  # per new delta: {"changes": {rel: text}} or an exception
        self.refine_amend_calls: list[tuple] = []
        self.refine_decision_calls: list[tuple] = []

    def fetch_base(self, base):
        return self.base_sha

    def _verify_checkout(self, sha):
        return self.wt_root

    # ---- Method C finalization (Issue #2033) ----
    def commit_paths(self, path, rels, message, *, allow_empty=False):
        self.commits = getattr(self, "commits", [])
        self.commit_empty_allowed.append(allow_empty)
        if not self.dirty_text.strip() and not rels and not allow_empty:
            raise GitError("빈 커밋은 명시적으로 허용된 경우에만 가능합니다")
        if self.dirty_text.strip() and {l[3:].strip() for l in self.dirty_text.splitlines() if l.strip()} != set(rels):
            raise GitError("커밋 대상이 의도한 파일과 다릅니다")
        self.commit_parent_sha = self.local_head
        self.commit_message = message
        self.commits.append((list(rels), message))
        self.local_head = "f" * 40
        self.ancestor_pairs.add((self.commit_parent_sha, self.local_head))
        self.changed[self.local_head] = list(rels)
        self.committed_rels = getattr(self, "committed_rels", set()) | set(rels)
        self.dirty_text = ""
        return self.local_head

    def changed_paths(self, path):
        return {line[3:].strip() for line in self.dirty_text.splitlines() if line.strip()}

    def commit_parent(self, path):
        return self.commit_parent_sha

    def commit_subject(self, path):
        return self.commit_message or ""


    def push_branch(self, path, branch):
        self.pushes = getattr(self, "pushes", [])
        if self.push_error:
            raise GitError(self.push_error)
        self.pushes.append(branch)
        self.remote[branch] = self.local_head

    def push_owned_fix(self, path, branch, remote_sha, local):
        self.owned_fix_pushes = getattr(self, "owned_fix_pushes", [])
        if self.push_error:
            raise GitError(self.push_error)
        self.owned_fix_pushes.append((branch, remote_sha, local))
        self.remote[branch] = local


    def changed_between(self, old, new):
        return list(self.changed_between_paths)


    def verify_refine_outcome(self, sha, cli, shard, base, timeout=1800, judgments=None):
        """#9928: a cross-shard Stage's CLI verify; success unless `refine_verify_fail` names this shard."""
        from warroom.gitops import VerifyOutcome
        self.__dict__.setdefault("refine_verify_calls", []).append((sha, cli, shard, base))
        self.__dict__.setdefault("refine_verify_judgments", []).append(judgments)
        failed = shard in self.__dict__.get("refine_verify_fail", ())
        return VerifyOutcome(not failed, "accounting 1건: missing" if failed else "", code=1 if failed else 0)


    def merge_base(self, path, left, right):
        return self.__dict__.get("merge_base_sha", "b" * 40)

    def refine_decisions(self, worktree, cli, shard, base, senses=None, *, timeout=900):
        self.refine_decision_calls.append((shard, base, tuple(sorted(senses or ()))))
        return self.__dict__.get("refine_decisions_result", {"shard": shard, "base": base, "decisions": [], "rows": []})

    def refine_amend(self, worktree, cli, shard, base, rel_input, *, timeout=900):
        """A refinement `amend` (#6555): a planned result is {"changes": {rel: text}} (optionally "fail_after_write":
        the first file is written, then an operational failure) or an exception raised before any write
        (RefineAmendRejected = the delta was refused; GitError = an operational failure). The same delta again
        rebuilds the same bytes from base, as the CLI does."""
        wt = Path(worktree)
        text = (wt / rel_input).read_text("utf-8")
        self.refine_amend_calls.append((shard, base, text))
        state = self.__dict__.setdefault("refine_amend_requests", {})   # delta -> changes
        if text not in state:
            result = self.refine_amend_results.pop(0) if self.refine_amend_results else {"changes": {}}
            if isinstance(result, Exception):
                raise result
            state[text] = result["changes"]
            if result.get("fail_after_write"):
                rel, body = next(iter(result["changes"].items()))
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                (wt / rel).write_text(body, "utf-8")
                self.dirty_text = f" M {rel}\n"
                raise GitError("s4-cli amend 실패(exit 1): EIO while replacing outputs")
        changes = state[text]
        for rel, body in changes.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(body, "utf-8")
        self.dirty_text = "".join(f" M {rel}\n" for rel in changes)
        outputs = {rel: hashlib.sha256(body.encode("utf-8")).hexdigest() for rel, body in changes.items()}
        return {"status": "applied", "outputs": outputs}


    def row_count(self, rev, rel):
        return self.row_counts.get(rel)


    def contains_on_base(self, sha, base):
        return self.on_base

    def create_worktree(self, path, branch, base):
        Path(path).mkdir(parents=True)
        if getattr(self, "on_create", None):
            self.on_create(Path(path))
        self.reg[str(path)] = branch
        self.created.append((str(path), branch))

    def registered(self, path):
        return self.reg.get(str(path))

    def worktree_gitdir(self, path):
        if self.gitdir_error:
            raise GitError(self.gitdir_error)
        return Path("/repo/.git/worktrees") / Path(path).name

    def dirty(self, path):
        return self.dirty_text

    def head(self, path):
        return self.local_head

    def remote_head(self, branch):
        v = self.remote.get(branch)
        if isinstance(v, Exception):
            raise v
        return v

    def fast_forward_open_pr(self, path, branch, pr_head_sha, protected_paths, *, recheck=None):
        path = Path(path)
        if self.registered(path) != branch:
            raise FastForwardBlocked("not the owned worktree")
        self.worktree_gitdir(path)
        if self.dirty(path).strip():
            raise FastForwardBlocked("dirty worktree")
        local = self.head(path)
        remote = self.remote_head(branch)
        if remote is None:
            raise FastForwardBlocked("remote branch missing")
        if remote != pr_head_sha:
            raise FastForwardRace("PR/remote mismatch")
        if local == pr_head_sha:
            return local
        if (local, pr_head_sha) not in self.fast_forward_ancestors:
            raise FastForwardBlocked("local is not ancestor")
        if set(self.fast_forward_changed_paths) & protected_paths:
            raise FastForwardBlocked("protected artifact changed")
        self.fast_forward_calls.append((str(path), branch, pr_head_sha, set(protected_paths)))
        if self.fast_forward_recheck_effect:
            self.fast_forward_recheck_effect()
        if recheck is not None:
            recheck()
        if self.remote_head(branch) != pr_head_sha:
            raise FastForwardRace("remote moved during recheck")
        if self.head(path) != local or self.dirty(path).strip():
            raise FastForwardBlocked("worktree changed during recheck")
        self.local_head = pr_head_sha
        return local

    def verify_owned(self, path, branch):
        try:
            Path(path).resolve().relative_to(self.wt_root.resolve())
        except ValueError:
            raise CleanupBlocked("outside worktrees dir")
        reg = self.reg.get(str(path))
        if not Path(path).exists():
            if reg is not None:
                raise CleanupBlocked("registered but missing")
            return False
        if reg != branch:
            raise CleanupBlocked(f"not registered with {branch}")
        return True

    def delete_remote_branch(self, branch, expected_sha):
        if self.push_error:
            raise GitError(self.push_error)
        assert self.remote.get(branch) == expected_sha
        self.remote[branch] = None
        self.remote_deleted.append(branch)

    def discard_owned(self, path, branch):
        import shutil
        if self.verify_owned(path, branch):
            shutil.rmtree(path)
            self.reg.pop(str(path), None)
        self.discarded.append((str(path), branch))

    def integrate(self, path, branch, base, sha):
        if self.integrate_error:
            raise self.integrate_error
        before = self.local_head
        if (str(path), sha) not in self.integrated:
            self.integrated.append((str(path), sha))
        if self.integrate_updates_head:
            self.local_head = sha
            self.ancestor_pairs.add((before, sha))
        return self.local_head

    def verified_supervisor_integration(self, path, branch, base, old_head, new_head):
        self.integration_proof_calls.append((str(path), branch, base, old_head, new_head))
        return self.registered(path) == branch and self.head(path) == new_head and self.base_sha == new_head \
            and (str(path), new_head) in self.integrated and (old_head, new_head) in self.ancestor_pairs

    def contains(self, path, sha):
        """An integrated commit, the worktree HEAD itself or a recorded ancestor of it."""
        return ((str(path), sha) in self.integrated or sha == self.local_head
                or (sha, self.local_head) in self.ancestor_pairs)

    def push_approved_maintainer_integration(self, path, branch, pr_head_sha, batch_head_sha, merge_sha,
                                             protected_paths, *, recheck=None):
        if self.maintainer_sync_error:
            raise self.maintainer_sync_error
        path = Path(path)
        self.maintainer_sync_calls.append((str(path), branch, pr_head_sha, batch_head_sha, merge_sha,
                                           set(protected_paths)))
        if self.registered(path) != branch:
            raise IntegrationBlocked("not the owned worktree")
        self.worktree_gitdir(path)
        if self.dirty(path).strip():
            raise IntegrationBlocked("dirty worktree")
        local = self.head(path)
        if not self.contains(path, merge_sha):
            raise IntegrationBlocked("approved merge missing")
        if self.maintainer_changed_paths & set(protected_paths):
            raise IntegrationBlocked("protected artifact changed")
        remote = self.remote_head(branch)
        expected = {batch_head_sha, local}
        if pr_head_sha not in expected or remote not in expected:
            raise IntegrationBlocked("unexpected PR or remote HEAD")
        if remote != pr_head_sha:
            raise GitTransient("PR API / remote lag")
        if recheck is not None:
            recheck(pr_head_sha)
        if local != pr_head_sha:
            if remote != batch_head_sha:
                raise IntegrationBlocked("remote moved")
            self.maintainer_pushes.append((branch, pr_head_sha, local))
            self.remote[branch] = local
            if self.maintainer_after_push:
                self.maintainer_after_push(local)
            if recheck is not None:
                recheck(local)
        if self.remote_head(branch) != local or self.head(path) != local or self.dirty(path).strip():
            raise IntegrationBlocked("post-push verification failed")
        return local


    def is_ancestor(self, ancestor, descendant, *, path=None):
        return ancestor == descendant or (ancestor, descendant) in self.ancestor_pairs


    def changed_files(self, sha):
        return self.changed.get(sha, ["README.md"])   # default: a documentation-only fix

    def remove_diagnosis_worktree(self, path, branch, base_sha):
        if self.block:
            raise CleanupBlocked(self.block)
        if not Path(path).exists():
            return   # idempotent re-entry
        if self.dirty_text.strip() or self.local_head != base_sha:
            raise CleanupBlocked("dirty or moved")
        self.removed.append((str(path), branch))
        import shutil
        shutil.rmtree(path)
        self.reg.pop(str(path), None)

    def remove_owned(self, path, branch, pr_head, *, cleanup_proof=None, on_verified=None):
        if self.block:
            raise CleanupBlocked(self.block)
        registered = next((owner for key, owner in self.reg.items()
                           if Path(key).resolve() == Path(path).resolve()), None)
        if registered != branch and not cleanup_proof:
            raise CleanupBlocked("worktree registration is missing and no matching cleanup proof exists")
        if self.dirty_text.strip():
            raise CleanupBlocked("dirty")
        if self.local_head != pr_head:
            raise CleanupBlocked("head mismatch")
        if on_verified is not None:
            on_verified()
        self.removed.append((str(path), branch))
        import shutil
        shutil.rmtree(path)


class FakeGh:
    def __init__(self):
        self.open: list[dict] = []
        self.prs: dict[int, dict] = {}
        self.by_branch: dict[str, list] = {}
        self.branch_errors: dict[str, Exception] = {}
        self.files: dict[int, list | Exception] = {}
        self.pull_files_calls: list[int] = []
        self.refine_production_calls = 0
        self.branch_queries = 0
        self.closed, self.close_error = [], None
        self.reviews_, self.inline_, self.issue_ = [], [], []
        self.commit_ts = 0.0
        self.git = None
        self.created_prs: list[dict] = []
        self.issues: dict[int, dict] = {}        # urgent Issues: number -> {state, labels, title, body}
        self.issue_comments_: dict[int, list] = {}
        self.created: list[int] = []
        self.fail_create = self.fail_create_lost = self.fail_list = False
        self.fail_pull = False

    def maintainer_ci_failure(self, pr, head, branch):
        return getattr(self, "ci_failure", None)

    def maintainer_ci_diagnostic(self, event):
        return "Failed test identifiers: unavailable"

    def open_prs(self):
        return self.open


    def latest_refine_production(self, base, spec):
        self.refine_production_calls += 1
        return self.__dict__.get(f"latest_{spec.id}_pr")

    def create_pr(self, head, base, title, body, labels):
        self.created_prs = getattr(self, "created_prs", [])
        if getattr(self, "create_pr_error", None):
            # the response may be lost although the PR exists
            if getattr(self, "create_pr_lost", False):
                self._register(head, title, body, labels)
            raise self.create_pr_error
        self._register(head, title, body, labels)

    def _register(self, head, title, body, labels):
        n = 100 + len(self.created_prs)
        self.created_prs.append({"number": n, "head": head, "title": title, "body": body, "labels": labels})
        self.prs[n] = {"number": n, "state": "open", "merged": False, "head_sha": self.git.local_head, "head_ref": head,
                       "url": "", "merge_commit_sha": "", "title": title, "body": body, "base_ref": "master"}
        self.by_branch.setdefault(head, []).append({"number": n, "state": "OPEN", "headRefOid": self.git.local_head})

    def prs_for_branch(self, branch):
        self.branch_queries += 1
        if branch in self.branch_errors:
            raise self.branch_errors[branch]
        return self.by_branch.get(branch, [])

    def pull(self, n):
        if self.fail_pull:
            raise RuntimeError("pull failed")
        result = dict(self.prs[n])
        if result.get("head_ref") == "x":   # default from pr_info; preserve deliberate mismatch fixtures
            for branch, prs in self.by_branch.items():
                if any(pr.get("number") == n for pr in prs):
                    result["head_ref"] = branch
                    break
        branch = result.get("head_ref")
        if self.git is not None and result.get("state") == "open" and isinstance(branch, str) and branch != "x":
            self.git.remote.setdefault(branch, result.get("head_sha"))
        return result

    def close_pr(self, n):
        if self.close_error:
            raise self.close_error
        self.prs[n] = self.prs[n] | {"state": "closed"}
        self.closed.append(n)

    # ---- Issues (Issue #1555) ----
    def urgent_issues(self):
        if self.fail_list:
            raise RuntimeError("issue list failed")
        return [{"number": n, "state": i["state"], "title": i["title"], "body": i["body"]}
                for n, i in sorted(self.issues.items()) if "urgent" in i["labels"]]

    def all_issues(self, since=None):
        self.all_issue_calls = getattr(self, "all_issue_calls", []) + [since]
        if self.fail_list:
            raise RuntimeError("issue list failed")
        return [{"number": n, "state": i["state"], "title": i["title"], "body": i["body"],
                 "created_at": i.get("created_at"), "labels": list(i["labels"]), "pull_request": False}
                for n, i in sorted(self.issues.items())]

    def create_issue(self, title, body, labels):
        if self.fail_create_lost:
            self.fail_create_lost = False
            return self._create_issue(title, body, labels, lost=True)
        if self.fail_create:
            raise RuntimeError("issue create failed")
        return self._create_issue(title, body, labels)

    def _create_issue(self, title, body, labels, lost=False):
        n = 100 + len(self.issues) + 1
        self.issues[n] = {"state": "open", "labels": list(labels), "title": title, "body": body,
                          "created_at": time.time()}
        self.created.append(n)
        if lost:
            raise RuntimeError("issue create response lost")
        return n

    def issue(self, n):
        i = self.issues.get(n, {"state": "open", "labels": [], "title": "", "body": ""})
        return {"number": n, "title": i["title"], "state": i["state"], "labels": i["labels"],
                "pull_request": False, "body": i["body"]}

    def edit_issue_title(self, n, title):
        self.issues[n]["title"] = title

    def reopen_issue(self, n):
        self.issues[n]["state"] = "open"

    def comment_issue(self, n, body):
        self.issue_comments_.setdefault(n, []).append({"body": body})

    def add_pr_reply(self, n, body, login="neverworkalone-agent"):
        comments = self.issue_comments_.setdefault(n, [])
        comment_id = max((int(comment.get("id", 0)) for comment in comments), default=0) + 1
        comments.append({"id": comment_id, "body": body, "user": {"login": login},
                         "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")})
        return comment_id

    def pull_files(self, n):
        self.pull_files_calls.append(n)
        if n in self.files:
            files = self.files[n]
        else:
            # A branch-linked fake PR represents the normal producer output unless a test supplies another file list.
            branch = self.pull(n).get("head_ref", "")
            parts = branch.split("-")
            if len(parts) >= 3 and parts[0] == "s3" and re.fullmatch(r"\d{3}", parts[-1]):
                shard = parts[-1]
                files = [{"path": f"data/relations/relation-{shard}.jsonl"}]
            elif (len(parts) >= 4 and parts[0] in "abcd" and re.fullmatch(r"\d{3}", parts[-2])
                    and re.fullmatch(r"\d{2}", parts[-1])):
                method, shard, batch = parts[0], parts[-2], parts[-1]
                producer = "-".join(parts[1:-2])
                files = [{"path": f"data/relation-candidates/{shard}/"
                                  f"{shard}_{batch}_{method}_{producer}.jsonl"}]
            else:
                files = []
        if isinstance(files, Exception):
            raise files
        return files

    def reviews(self, n): return self.reviews_

    def required_check(self, head):
        return getattr(self, "checks", {}).get(head)

    def merge_squash(self, n, head):
        if getattr(self, "merge_error", None):
            raise self.merge_error
        self.merged_squash = getattr(self, "merged_squash", []) + [(n, head)]
    def inline_comments(self, n): return self.inline_
    def issue_comments(self, n): return self.issue_comments_.get(n, self.issue_)
    def commit_time(self, sha): return self.commit_ts


class _WorldTmp(tempfile.TemporaryDirectory):
    """World's tmp dir: every exit path (tearDown, addCleanup, a test's own cleanup(), `with`) closes the World's idle
    anchors before the directory is deleted."""

    def __init__(self):
        super().__init__()
        self.anchors = []

    def cleanup(self):
        anchors, self.anchors = self.anchors, []
        for conn in anchors:
            conn.close()
        super().cleanup()


def assign_profiles(cfg: dict, roles=("stage4", "d1", "d2"), *, suffix: str = "", only=None) -> dict:
    """Move each producer's direct model/effort pin into a profile (`<producer><suffix>`) assigned to `roles` (#9934: a
    refinement Stage runs only on its own `assignments.<role>`, never on a producer pin). `only` limits it to those
    producers; the rest keep their pin (e.g. a Maintainer-only model)."""
    profiles, assign = cfg.setdefault("model_profiles", {}), cfg.setdefault("assignments", {})
    for pid, p in cfg["producers"].items():
        if only is not None and pid not in only:
            continue
        pin = {k: p.pop(k) for k in ("model", "effort", "permission_profile", "fast") if k in p}
        if pin:
            profiles[pid + suffix] = {"adapter": p["adapter"], **pin}
            for role in roles:
                assign.setdefault(role, {})[pid] = pid + suffix
    return cfg


class World:
    # Test-only speed-up (#3801): an idle sqlite3 connection (never queried) on the Store's DB, so the per-call
    # connections of Store._conn() are not the last close (no WAL checkpoint/-wal delete on each).

    @property
    def store(self):
        return self._store

    @store.setter
    def store(self, store):   # a test re-creating the Store gets its own anchor, all closed before tmp is deleted
        self._store = store
        anchor = sqlite3.connect(store.path, timeout=30, check_same_thread=False)
        anchor.execute("PRAGMA journal_mode=WAL")   # joins the WAL (opens -shm); no query or transaction ever runs
        self.tmp.anchors.append(anchor)

    def __init__(self, models=None):
        self.tmp = _WorldTmp()
        root = Path(self.tmp.name)
        self.paths = Paths(repo_root=root, local=root / "local")
        self.paths.ensure()
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self.cfg["poll_seconds"] = 0
        self.cfg["rate_limit_backoff_seconds"] = 10
        self.store = Store(self.paths.db)
        self.adapter, self.git, self.gh = FakeAdapter(), FakeGit(self.paths.worktrees), FakeGh()
        self.gh.git = self.git
        self.now = 1_000_000.0
        self.sup = self.make_sup()
        self.sup_runner_ok()

    parallel_s3 = False   # the serial refinement path stays covered; test_issue_3149 turns the parallel path on
    intake = False        # autonomous ERROR intake (#3349) is off here so legacy tests keep observing their plain ERROR

    def make_sup(self):
        sup = Supervisor(self.paths, self.cfg, self.store, self.runner_obj(), self.adapter,
                         self.gh, self.git, {"GH_CONFIG_DIR": "x"}, clock=lambda: self.now)
        sup.parallel_new_s3 = self.parallel_s3
        if not self.intake:
            sup.maint._intake_errors = lambda: None
        return sup

    def runner_obj(self):
        from tests.fake_runner import ScriptedRunner
        previous = getattr(self, "runner", None)
        self.runner = ScriptedRunner()
        if previous is not None:            # the chunk CLI's checkpoint outlives a Supervisor instance, like the worktree
            self.runner.s4 = previous.s4
        return self.runner

    def sup_runner_ok(self):
        self.runner.ok_auth(self.cfg["expected_account"])
        self.runner.set_batches(canon={1: 1000}, done={})

    def pr_info(self, n=7, head=HEAD1, state="open", merged=False, head_ref="x", merge_sha=""):
        self.gh.prs[n] = {**self.gh.prs.get(n, {}),   # a new HEAD of the same PR keeps its title, body and base
                          "number": n, "state": state, "merged": merged, "head_sha": head,
                          "head_ref": head_ref, "url": "", "merge_commit_sha": merge_sha}

    def tick(self, n=1):
        for _ in range(n):
            self.sup.tick()

    def start(self, mode="single", model="codex", method="s3"):
        ok, msg = control.start(self.store, model, method, mode, cfg=self.sup.cfg)   # the Supervisor's current (reloaded) config
        assert ok, msg

    def row(self, model="codex", method="s3"):
        return self.store.active_batch(model, method) or self.store.latest_batch(model, method)


REFINE_PRODUCERS = {
    "claude": {"adapter": "claude", "model": "claude-x", "effort": "high"},
    "codex": {"adapter": "codex", "model": "gpt-x", "effort": "high"},
}


def stage3_done(store, sha: str = "m" * 40) -> None:
    """The kept `s3_ok_001..428` records (#10357): the only gate of the first new Stage 4 / D1 shard 001."""
    with store._conn() as c:
        c.executemany("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      [(f"s3_ok_{n:03d}", sha) for n in range(1, 429)])


def refine_world(test=None, producers=None, chunks: int = 2) -> "World":
    """A World whose Refinement line (`s3`) starts Stage 4 shard 001 as one serial chunk run per AI process."""
    w = World()
    if test is not None:
        test.addCleanup(w.tmp.cleanup)
    w.cfg["producers"] = json.loads(json.dumps(producers or REFINE_PRODUCERS))
    assign_profiles(w.cfg)
    stage3_done(w.store)
    w.runner.s4.chunks = chunks
    return w

