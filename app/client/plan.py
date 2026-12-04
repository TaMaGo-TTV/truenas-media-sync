"""Client: Vorschau, was mit der aktuellen Auswahl und den Regeln synchronisiert würde.

Die Sync-Engine nutzt später dieselben Bausteine (Dateiliste vom Host, Auswahl, Filter).
"""

from dataclasses import dataclass, field

from app.client.hostapi import HostClient
from app.client.rules import Filter
from app.client.selection import Selection, covers

EXAMPLES_PER_REASON = 5


@dataclass
class SharePreview:
    name: str
    in_selection_files: int = 0
    in_selection_bytes: int = 0
    accepted_files: int = 0
    accepted_bytes: int = 0
    excluded: dict[str, int] = field(default_factory=dict)  # Art -> Anzahl
    examples: list[dict] = field(default_factory=list)  # {path, reason}
    missing: bool = False  # Freigabe gibt es beim Host nicht (mehr) oder ist nicht erlaubt

    @property
    def excluded_files(self) -> int:
        return sum(self.excluded.values())


@dataclass
class Preview:
    shares: list[SharePreview]

    @property
    def accepted_files(self) -> int:
        return sum(s.accepted_files for s in self.shares)

    @property
    def accepted_bytes(self) -> int:
        return sum(s.accepted_bytes for s in self.shares)

    @property
    def excluded_files(self) -> int:
        return sum(s.excluded_files for s in self.shares)


def build_preview(host: HostClient, selections: list[Selection], rule_filter: Filter) -> Preview:
    allowed = {s["id"]: s["name"] for s in host.manifest().get("shares", [])}
    previews = []
    for share_id in dict.fromkeys(s.share_id for s in selections):
        mine = [s for s in selections if s.share_id == share_id]
        name = allowed.get(share_id, mine[0].share_name)
        result = SharePreview(name=name)
        previews.append(result)
        if share_id not in allowed:
            result.missing = True
            continue
        for item in host.iter_files(share_id):
            path, size = item["path"], item["size"]
            if not covers(selections, share_id, path):
                continue
            result.in_selection_files += 1
            result.in_selection_bytes += size
            accepted, kind, message = rule_filter.check(path, size)
            if accepted:
                result.accepted_files += 1
                result.accepted_bytes += size
                continue
            result.excluded[kind] = result.excluded.get(kind, 0) + 1
            if sum(1 for e in result.examples if e["kind"] == kind) < EXAMPLES_PER_REASON:
                result.examples.append({"path": path, "reason": message, "kind": kind})
    return Preview(previews)
