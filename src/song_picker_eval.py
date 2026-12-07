"""Offline evaluation of the song judge against past admin approvals.

An *entry* is one historical decision::

    {
      "title": "Dark Hollow",                       # setlist title
      "approved": {"id": "...", "name": "...", "artist": "...", "album": "..."},
      "candidates": [ {...Spotify candidate dicts...} ]
    }

``evaluate`` asks the judge to choose among the candidates (using the *other*
entries as house-style examples, i.e. leave-one-out so a song never sees its own
answer) and reports how often it agrees with the admin, plus the
coverage/precision trade-off at different auto-approve thresholds.
"""
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from src.song_picker import CONFIDENT, SongPicker


@dataclass
class EvalRow:
    title: str
    approved_id: str
    approved_label: str
    in_candidates: bool
    picked_id: Optional[str]
    picked_label: Optional[str]
    confidence: float
    reason: str
    outcome: str
    agreed: bool


@dataclass
class EvalReport:
    rows: List[EvalRow] = field(default_factory=list)
    thresholds: Sequence[float] = (0.6, 0.7, 0.8, 0.85, 0.9, 0.95)

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def retrieval_recall(self) -> float:
        return _ratio(sum(r.in_candidates for r in self.rows), self.total)

    @property
    def agreement(self) -> float:
        """Share of all songs where the judge's pick equals the admin's."""
        return _ratio(sum(r.agreed for r in self.rows), self.total)

    @property
    def agreement_when_retrievable(self) -> float:
        """Agreement among songs whose approved track was in the candidate pool."""
        pool = [r for r in self.rows if r.in_candidates]
        return _ratio(sum(r.agreed for r in pool), len(pool))

    def at_threshold(self, threshold: float) -> Dict[str, float]:
        """Coverage and precision if only picks with confidence >= threshold auto-approve."""
        chosen = [r for r in self.rows if r.picked_id and r.confidence >= threshold and r.outcome != 'llm_error']
        return {
            'threshold': threshold,
            'auto_approved': len(chosen),
            'coverage': _ratio(len(chosen), self.total),
            'precision': _ratio(sum(r.agreed for r in chosen), len(chosen)),
            'wrong_auto_picks': sum(not r.agreed for r in chosen),
        }

    def summary(self) -> str:
        lines = [
            f"Songs evaluated:                 {self.total}",
            f"Approved track in candidates:    {self.retrieval_recall:.1%}",
            f"Judge agrees with admin (all):   {self.agreement:.1%}",
            f"Judge agrees (when retrievable): {self.agreement_when_retrievable:.1%}",
            "",
            "threshold  auto-approved  coverage  precision  wrong auto-picks",
        ]
        for t in self.thresholds:
            m = self.at_threshold(t)
            lines.append(
                f"{t:>9.2f}  {m['auto_approved']:>13}  {m['coverage']:>8.1%}  {m['precision']:>9.1%}  {m['wrong_auto_picks']:>16}"
            )
        return "\n".join(lines)

    def disagreements(self) -> List[EvalRow]:
        return [r for r in self.rows if not r.agreed]


def _ratio(n: int, d: int) -> float:
    return (n / d) if d else 0.0


def _label(track: Optional[Dict[str, Any]]) -> Optional[str]:
    if not track:
        return None
    return f"{track.get('name')} - {track.get('artist')} ({track.get('album')})"


async def evaluate(
    entries: List[Dict[str, Any]],
    picker: SongPicker,
    threshold: float = 0.85,
    max_examples: int = 25,
) -> EvalReport:
    """Run the judge over historical entries (leave-one-out) and score agreement."""
    report = EvalReport()
    for i, entry in enumerate(entries):
        others = entries[:i] + entries[i + 1:]
        examples = [
            {
                'song_title': o['title'],
                'spotify_track_name': o['approved'].get('name'),
                'artist': o['approved'].get('artist'),
                'album': o['approved'].get('album'),
            }
            for o in others[-max_examples:]
        ]
        approved = entry['approved']
        candidates = entry.get('candidates', [])
        decision = await picker.decide(entry['title'], candidates, examples, threshold=threshold)
        picked_id = decision.chosen['id'] if decision.chosen else None
        report.rows.append(EvalRow(
            title=entry['title'],
            approved_id=approved['id'],
            approved_label=_label(approved) or '',
            in_candidates=any(c['id'] == approved['id'] for c in candidates),
            picked_id=picked_id,
            picked_label=_label(decision.chosen),
            confidence=decision.confidence,
            reason=decision.reason,
            outcome=decision.outcome,
            agreed=bool(picked_id and picked_id == approved['id']),
        ))
    return report


def load_entries(path: str) -> List[Dict[str, Any]]:
    with open(path, encoding='utf-8') as f:
        return json.load(f)
