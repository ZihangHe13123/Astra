"""Session identity and evidence shared by the evaluator and the writer."""

from dataclasses import dataclass
from pathlib import Path

from .clean import CleanSession


@dataclass
class Session:
    key: str
    title: str
    workspace: str
    root: str
    project: str
    source: str
    layer: str
    reading: dict
    clean: CleanSession

    @property
    def owners(self):
        return sum(t.kind == "owner" for t in self.clean.turns)

    @property
    def chars(self):
        return sum(len(t.text) for t in self.clean.turns)

    def span(self):
        dates = [t.ts for t in self.clean.turns]
        return min(dates), max(dates)


def project_names(rows):
    projects = {}
    used = set()
    for _, _, _, ws, root in sorted(rows, key=lambda r: (r[3] or "", r[4] or "")):
        if ws and root and ws not in projects:
            stem = Path(root.replace("\\", "/")).name or ws
            name, n = stem, 1
            while name in used:
                n += 1
                name = f"{stem}#{n}"
            projects[ws] = name
            used.add(name)
    return projects
