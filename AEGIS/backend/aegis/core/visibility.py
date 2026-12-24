"""Which files of the workspace a command can see.

A rule about files must also hold for commands. If it did not, a rule that blocks ``.env`` would
stop ``file.read`` but not ``cat .env``. So AEGIS works out which files the agent may read without
asking. The executor covers every other file before it starts a command, git or an MCP server.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from .actions import ActionType, parse_action
from .globs import PatternSet
from .policy import (
    Context,
    LoadedPolicy,
    Outcome,
    Sensitivity,
    action_matches,
    conditions_hold,
)
from .resources import resolve

ROOT = "workspace:/"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FileRule(_Model):
    paths: tuple[str, ...]
    at_least: Sensitivity | None = None
    at_most: Sensitivity | None = None
    any_spelling: bool = False
    """Also match ``Docs`` for ``docs``. The policy engine does this for every rule that restricts.
    Rules that hide files always do it, whatever this field says."""


class VisibleFiles(_Model):
    """A file is visible when the agent is registered for it, a rule shows it, and no rule hides
    it. Silence hides it."""

    permitted: tuple[str, ...]
    show: tuple[FileRule, ...]
    hide: tuple[FileRule, ...]
    levels: tuple[tuple[str, Sensitivity], ...] = ()


def visible_files(
    ctx: Context, policies: Sequence[LoadedPolicy], *, approved: bool
) -> VisibleFiles:
    """Read the policies as if the agent asked for ``file.read``, once for each file.

    ``approved``: a person said yes to this exact command. Then it also sees the files that need
    an approval. Files that a rule blocks stay hidden.
    """
    probe = resolve(parse_action(ActionType.FILE_READ, {"path": "any"}))
    show: list[FileRule] = []
    hide: list[FileRule] = []
    for policy in policies:
        for rule in policy.document.rules:
            other = rule.when.model_copy(
                update={"sensitivity_at_least": None, "sensitivity_at_most": None}
            )
            if (
                not rule.enabled
                or not action_matches(rule.actions, probe.type)
                or (rule.roles is not None and ctx.agent.role not in rule.roles)
                or not conditions_hold(other, probe, ctx, Sensitivity.INTERNAL, fuzzy=False)
            ):
                continue
            files = FileRule(
                paths=tuple(rule.resources),
                at_least=rule.when.sensitivity_at_least,
                at_most=rule.when.sensitivity_at_most,
                any_spelling=rule.effect is not Outcome.ALLOW,
            )
            asks = rule.effect is Outcome.REQUIRE_APPROVAL
            if rule.effect is Outcome.ALLOW or (asks and approved):
                if not policy.baseline:  # the baseline can only restrict
                    show.append(files)
            else:
                hide.append(files)
    needs_levels = any(r.at_least or r.at_most for r in (*show, *hide))
    return VisibleFiles(
        permitted=ctx.agent.permitted_resources,
        show=tuple(show),
        hide=tuple(hide),
        levels=tuple((r.pattern, r.level) for p in policies for r in p.document.sensitivity)
        if needs_levels
        else (),
    )


State = tuple[int, ...]


class View:
    """The rules of ``VisibleFiles``, ready to walk through a folder tree."""

    def __init__(self, files: VisibleFiles) -> None:
        self._sets: list[PatternSet] = []
        self._permitted = self._add(files.permitted)
        self._show = [
            (self._add(r.paths, fuzzy=r.any_spelling), r.at_least, r.at_most) for r in files.show
        ]
        self._hide = [(self._add(r.paths, fuzzy=True), r.at_least, r.at_most) for r in files.hide]
        self._levels = [
            (level, self._add([p for p, at in files.levels if at is level], fuzzy=True))
            for level in sorted({at for _, at in files.levels}, key=lambda s: -s.rank)
        ]
        self.start: State = self.feed(tuple(s.start for s in self._sets), ROOT)

    def _add(self, patterns: Sequence[str], *, fuzzy: bool = False) -> int:
        self._sets.append(PatternSet(patterns, fuzzy=fuzzy))
        return len(self._sets) - 1

    def feed(self, state: State, text: str) -> State:
        return tuple(s.feed(at, text) for s, at in zip(self._sets, state, strict=True))

    def shows(self, state: State) -> bool:
        def hit(index: int) -> bool:
            return self._sets[index].accepts(state[index])

        level: Sensitivity | None = None

        def applies(rule: tuple[int, Sensitivity | None, Sensitivity | None]) -> bool:
            nonlocal level
            index, at_least, at_most = rule
            if not hit(index):
                return False
            if at_least is None and at_most is None:
                return True
            if level is None:
                found = [name for name, position in self._levels if hit(position)]
                level = found[0] if found else Sensitivity.INTERNAL
            return (at_least is None or level.rank >= at_least.rank) and (
                at_most is None or level.rank <= at_most.rank
            )

        return (
            hit(self._permitted)
            and any(applies(r) for r in self._show)
            and not any(applies(r) for r in self._hide)
        )

    def shows_path(self, path: str) -> bool:
        return self.shows(self.feed(self.start, path))
