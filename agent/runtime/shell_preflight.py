"""Per-invocation shell checks. Keep local script bodies out of automatic review evidence."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from .auto_review import ShellReviewFacts, shell_review_facts
from .protected_files import installation_paths
from .shell_parse import Dialect, ParserBudgetExceeded, ParserLimits, ShellText, inspect_shell, parser_budget
from .shell_scripts import LocalScript, ScriptWorkspace, inspect_local_scripts, local_script_inputs


class IncompleteShellScan(Exception):
    """The applicable structural floor could not finish. No approval may release the call."""


@dataclass(frozen=True, repr=False)
class ShellAssessment:
    hard_steps: int
    review_steps: int
    facts: ShellReviewFacts | None
    review_limit: ParserBudgetExceeded | None
    local_scripts: tuple[LocalScript, ...]
    has_candidates: bool
    tree: ShellText
    namespace: ScriptWorkspace | None
    directory_ids: tuple[tuple[int, int] | None, ...]

    @property
    def may_mask_pipeline_exit(self) -> bool:
        """Flag explicit last-stage semantics without inferring a verdict from stdout."""
        disabled = False
        for command in self.tree.commands:
            if disabled and command.piped:
                return True
            words = command.words
            if words[:1] == ["set"]:
                for option, value in zip(words[1:], words[2:]):
                    if option in {"-o", "+o"} and value == "pipefail":
                        disabled = option == "+o"
        return False

    def verify_scripts(self) -> None:
        if self.namespace is None:
            return
        if self.namespace.directory_ids() != self.directory_ids:
            raise ValueError("The shell working directory or mount changed after preflight")
        if not self.has_candidates:
            return
        try:
            with parser_budget(self.tree.source):
                inputs = local_script_inputs(self.tree, self.namespace)
        except ParserBudgetExceeded as exc:
            raise ValueError("Local script inputs could not be revalidated within the hard limit") from exc
        if inputs != self.local_scripts:
            raise ValueError("Local script target, content or working directory changed after shell preflight")


def assess_shell(
    command: str,
    dialect: Dialect,
    namespace: ScriptWorkspace | None,
    *,
    safety_paths: tuple[Path, ...] = (),
    hard_limits: ParserLimits | None = None,
    review_limits: ParserLimits | None = None,
    cache: bool = True,
    stop: threading.Event | None = None,
    check_hard=None,
) -> ShellAssessment:
    try:
        with parser_budget(command, stage="hard", limits=hard_limits, cache=cache, stop=stop) as hard:
            tree = inspect_shell(command, dialect)
            directory_ids = namespace.directory_ids() if namespace else ()
            observation = inspect_local_scripts(tree, namespace) if namespace is not None else None
            scripts = observation.inputs if observation is not None else ()
            for script in scripts:
                if script.dialect is not None:
                    inspect_shell(script.text, script.dialect)
            mounted_deletions = check_hard(tree, scripts) if check_hard is not None else None
    except (ValueError, OSError) as exc:
        if getattr(exc, "code", None) is not None:
            raise
        raise IncompleteShellScan(f"{dialect} shell structure could not be verified: {exc}") from exc

    # The second allowance starts only after all applicable structural checks returned.
    issue = None
    facts = None
    try:
        with parser_budget(command, stage="review", limits=review_limits, cache=cache, stop=stop) as review:
            host_paths = namespace is not None and namespace.host_home and namespace.cwd is not None
            workspace = namespace.host_root if namespace is not None and host_paths else None
            cwd = Path(namespace.cwd) if namespace is not None and namespace.cwd is not None and host_paths else None
            protected = frozenset(
                name for path in installation_paths(*safety_paths) for name in (path.absolute(), path.resolve())
            )
            facts = shell_review_facts(
                command,
                cwd,
                workspace,
                protected,
                dialect=dialect,
                script_root=workspace,
                host_paths=host_paths,
                observed=scripts, issues=observation.issues if observation else (), mounted_deletions=mounted_deletions or frozenset(),
            )
            review_steps = review.used
    except ParserBudgetExceeded as exc:
        issue, review_steps = exc, exc.used
    return ShellAssessment(
        hard.used,
        review_steps,
        facts,
        issue,
        scripts,
        bool(observation and observation.has_candidates),
        tree,
        namespace,
        directory_ids,
    )
