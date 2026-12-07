"""Glue between a parsed setlist and the song judge.

Given the per-song matches built by ``JamBot.find_song_matches`` this decides, for
each song without a stored preferred version, whether the LLM judge is confident
enough to pick it without a human.

Modes (server default from ``JAMBOT_AUTO_PICK_MODE``, overridable per guild with
``/jambot-autopick``):

    off     today's behaviour, the judge is never called
    shadow  the judge runs and its decision is logged, but nothing about the
            approval flow changes (use this to measure agreement before trusting it)
    auto    confident picks are saved as the preferred version (marked 'auto') and
            the playlist posts without a human step. Songs the judge is unsure
            about go to the normal admin approval DM, with the judge's ranking and
            reasoning attached.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from src.config import Config
from src.logger import logger
from src.song_picker import (
    CONFIDENT,
    LLM_ERROR,
    NO_CANDIDATES,
    NO_GOOD_MATCH,
    PickDecision,
    SongPicker,
)
from src.song_titles import strip_key_suffix

VALID_MODES = ("off", "shadow", "auto")


@dataclass
class AutoPickSettings:
    mode: str
    threshold: float
    mode_source: str = "default"       # 'guild' or 'default'
    threshold_source: str = "default"


@dataclass
class AutoPickReport:
    """What happened to each song, for notifications and logs."""

    auto_approved: List[Dict[str, Any]] = field(default_factory=list)
    needs_review: List[Dict[str, Any]] = field(default_factory=list)
    stored: List[str] = field(default_factory=list)

    @property
    def all_resolved(self) -> bool:
        return not self.needs_review


def track_view(track: Dict[str, Any]) -> Dict[str, Any]:
    """The subset of a candidate that is stored in selections / workflows."""
    return {k: track.get(k) for k in ('id', 'name', 'artist', 'album', 'url', 'uri')}


class AutoPickService:
    """Runs the judge over a setlist's songs and annotates the matches."""

    def __init__(self, db, picker: Optional[SongPicker] = None):
        self.db = db
        self.picker = picker or SongPicker()

    # -------------------------------------------------------------- settings

    def get_settings(self, guild_id: int) -> AutoPickSettings:
        """Effective settings: per-guild override, else server default."""
        mode = Config.AUTO_PICK_MODE if Config.AUTO_PICK_MODE in VALID_MODES else "off"
        threshold = Config.AUTO_PICK_THRESHOLD
        mode_source = threshold_source = "default"
        try:
            guild = self.db.get_auto_pick_settings(guild_id) or {}
        except Exception as e:
            logger.warning(f"Could not read auto-pick settings for guild {guild_id}: {e}")
            guild = {}
        if guild.get('mode') in VALID_MODES:
            mode, mode_source = guild['mode'], "guild"
        if guild.get('threshold') is not None:
            threshold, threshold_source = float(guild['threshold']), "guild"
        threshold = max(0.0, min(1.0, threshold))
        return AutoPickSettings(mode, threshold, mode_source, threshold_source)

    # ----------------------------------------------------------------- apply

    async def apply(
        self,
        guild_id: int,
        matches: List[Dict[str, Any]],
        spotify,
        settings: AutoPickSettings,
    ) -> AutoPickReport:
        """Judge every song without a stored version and annotate its match.

        Mutates ``matches`` in place:
          * ``auto_pick``       set when the judge is confident (mode 'auto')
          * ``suggestion``      judge's best guess for songs that need a human
          * ``judge_rejected``  True when the judge found no correct candidate
          * ``spotify_results`` options shown in the approval DM (judge-ranked in auto mode)
          * ``decision_id``     row in song_pick_decisions
        """
        report = AutoPickReport()
        examples: Optional[List[Dict[str, Any]]] = None
        limit = Config.AUTO_PICK_MAX_CANDIDATES

        for match in matches:
            title = match['title']
            if match.get('stored_version'):
                report.stored.append(title)
                continue

            clean_title = strip_key_suffix(title)
            try:
                candidates = await asyncio.to_thread(spotify.search_candidates, clean_title, limit)
            except Exception as e:
                logger.warning(f"Candidate search failed for {title!r}: {e}")
                candidates = []

            if examples is None:
                try:
                    examples = self.db.get_style_examples(guild_id)
                except Exception as e:
                    logger.warning(f"Could not load style examples for guild {guild_id}: {e}")
                    examples = []

            def refine(queries, _t=clean_title):
                return spotify.search_candidates(_t, limit, extra_queries=queries)

            decision = await self.picker.decide(
                clean_title, candidates, examples,
                threshold=settings.threshold, search_fn=refine, max_candidates=limit,
            )
            self._record(guild_id, settings, decision)
            match['decision_id'] = decision.decision_id

            if settings.mode == 'shadow':
                # No change to what admins see; just keep the normal 3 options.
                try:
                    match['spotify_results'] = await asyncio.to_thread(spotify.search_song, clean_title, 3)
                except Exception:
                    match['spotify_results'] = candidates[:3]
                report.needs_review.append({'title': title, 'decision': decision})
                continue

            self._annotate(match, decision, candidates)
            if match.get('auto_pick'):
                report.auto_approved.append({'title': title, 'decision': decision})
            else:
                report.needs_review.append({'title': title, 'decision': decision})

        return report

    # --------------------------------------------------------------- helpers

    def _annotate(self, match: Dict[str, Any], decision: PickDecision, candidates: List[Dict[str, Any]]) -> None:
        options = decision.ranking[:3] if decision.ranking else candidates[:3]
        match['spotify_results'] = [track_view(c) for c in options]

        if decision.is_confident:
            chosen = track_view(decision.chosen)
            match['auto_pick'] = {
                **chosen,
                'confidence': round(decision.confidence, 3),
                'reason': decision.reason,
                'flags': decision.flags,
            }
            # Make sure the pick is option 1 so reactions line up with what was chosen.
            if not match['spotify_results'] or match['spotify_results'][0].get('id') != chosen['id']:
                match['spotify_results'] = [chosen] + [r for r in match['spotify_results'] if r.get('id') != chosen['id']][:2]
            return

        if decision.outcome == NO_GOOD_MATCH:
            match['judge_rejected'] = True
            match['suggestion'] = {'reason': decision.reason, 'confidence': round(decision.confidence, 3)}
        elif decision.outcome in (NO_CANDIDATES, LLM_ERROR):
            # Nothing helpful to add; behave like the classic flow.
            if decision.outcome == LLM_ERROR:
                match['spotify_results'] = [track_view(c) for c in candidates[:3]]
        elif decision.chosen is not None:
            match['suggestion'] = {
                **track_view(decision.chosen),
                'confidence': round(decision.confidence, 3),
                'reason': decision.reason,
                'flags': decision.flags,
            }

    def _record(self, guild_id: int, settings: AutoPickSettings, decision: PickDecision) -> None:
        try:
            decision.decision_id = self.db.record_pick_decision(
                guild_id=guild_id,
                song_title=decision.song_title,
                mode=settings.mode,
                outcome=decision.outcome,
                model=decision.model,
                pick_track_id=decision.chosen['id'] if decision.chosen else None,
                confidence=decision.confidence,
                reason=decision.reason,
                flags=decision.flags,
                candidates=decision.candidates,
            )
        except Exception as e:
            logger.warning(f"Could not record pick decision for {decision.song_title!r}: {e}")


def all_songs_resolved(matches: List[Dict[str, Any]]) -> bool:
    """True when every song has a stored version or a confident auto pick."""
    return all(m.get('stored_version') or m.get('auto_pick') for m in matches)


def build_selections(matches: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Pre-selected tracks (stored versions and auto picks), keyed by string song number."""
    selections: Dict[str, Dict[str, Any]] = {}
    for m in matches:
        if m.get('stored_version'):
            selections[str(m['number'])] = m['stored_version']
        elif m.get('auto_pick'):
            pick = m['auto_pick']
            selections[str(m['number'])] = {
                **track_view(pick),
                'selection_source': 'auto',
                'auto_confidence': pick.get('confidence'),
                'auto_reason': pick.get('reason'),
            }
    return selections
