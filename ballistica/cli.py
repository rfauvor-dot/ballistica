"""Text-based stand-in for voice interaction.

Real speech I/O (ElevenLabs STT/TTS, matching Rick's Pearl/Lucia stack)
is not wired up here -- that needs API keys and a decision on the
runtime. This REPL exists to exercise the same query patterns the
voice interface will need to support, and to make the engine usable
today from a terminal. Reply tone is mode-aware: live-fire/calibration
answers stay terse and numeric, setup/status/small-talk replies are
more conversational -- see the handler methods below for the split.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path
import random
import re
import sys
import time

from dotenv import load_dotenv

# Idempotent: api.py also loads this, but cli.py needs its own copy so
# the LLM intent fallback works when this module is used standalone
# (python -m ballistica.cli), not just through the API server.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from .angle import solve_incline_angle
from .atmosphere import AtmosphereConditions, STANDARD_ATMOSPHERE
from .intent import classify_calibration_turn, extract_intent, extract_setup_fields
from .narrowing import (
    MAX_SPOKEN_LIST, confirm_question, distinct_name_hits, narrow_loads, narrow_rifles,
    next_rifle_question, short_list, which_load_question,
)
from .profiles import Load, ProfileStore, Rifle
from .rifle_names import (
    clean_maker, clean_spoken_name, maker_from_name, mentions_caliber, name_base, needs_maker,
    scheme_name, suggest_name,
)
from .narrowing import _spoken_numbers, rifle_barrel
from .shared_loads import family_label, is_estimate, share_into, share_load, spoken_estimate_note
from .downrange import energy_ft_lb, transonic_warning
from .reporting import format_table_text, report_for_point, report_table
from .trajectory import TrajectorySolver, WindCondition
from .units import moa_to_mrad
from .zero import find_minimum_spread_zero

HELP_TEXT = """\
Commands (voice-style phrasing is fine, punctuation is ignored):
  drop at <X> yards                        -- single-range query
  table [to <X> yards] [every <Y> yards]    -- full drop/windage table
  switch to <name>                         -- change active load (fuzzy match)
  switch rifle to <name>                   -- change active rifle
  what zero minimizes my spread out to <X> yards
  I'm seeing <N> clicks at <X> yards[, from <R> yards]  -- solve incline angle
  set conditions temp <T> pressure <P> altitude <A> humidity <H>
  set wind <speed> mph from <clock> oclock
  repeat solution / repeat elevation / repeat windage -- re-speak the last drop-at solution
  new load / new rifle                      -- guided voice setup, "cancel" to bail out,
                                                "skip" to pass on an optional field
  start calibration                         -- chrono the active load; read shots as numbers,
                                                "average", "discard that", "end calibration"
  status                                    -- show active rifle/load/atmosphere/wind
  wind check / check wind / what's my wind  -- wind alone, not the full status dump
  equipment check                           -- preflight: camera framing and focus (through the
                                                camera phone), the link, which rifle and ammunition
  list rifles / list loads
  help
  quit
"""

# Required fields for a new load/rifle to be saveable -- these can't be
# skipped, the interview keeps asking until they're answered.
_LOAD_REQUIRED = ["name", "bullet_weight_gr", "bc", "drag_model", "muzzle_velocity_fps", "zero_distance_yd"]
_LOAD_PROMPTS = {
    "name": "What do you want to call this load?",
    "bullet_weight_gr": "What's the bullet weight, in grains?",
    "bc": "What's the ballistic coefficient?",
    "drag_model": "G1 or G7 drag model?",
    "muzzle_velocity_fps": "What's the muzzle velocity, in feet per second?",
    "zero_distance_yd": "What yardage is it zeroed at?",
}

_RIFLE_REQUIRED = ["name", "scope_height_in", "optic_type"]
_RIFLE_PROMPTS = {
    "name": "What do you want to call this rifle?",
    "scope_height_in": "What's the scope height above bore, in inches?",
    # Asked early, right after the other required fields, because it
    # determines which optic-info questions make sense to ask next -- a
    # red dot has no magnification or focal plane at all. Added after a
    # real setup failure (Addendum 27): a Holosun 510C red dot couldn't
    # get through the interview because every optic-info question assumed
    # a magnified scope.
    "optic_type": "Is this a magnified scope or a red dot?",
}

# The rest of the same field set the manual Setup form has -- asked one at
# a time after the required fields, same as the required ones, but "skip"
# (or "none"/"not sure"/etc.) moves on without answering. Mirroring the
# manual form's full field list is deliberate: the voice flow used to stop
# at the required subset and silently never ask about scope info, twist
# rate, etc., which looked like the interview was incomplete/broken.
_LOAD_EXTRA_FIELDS = ["bullet_type", "powder", "powder_charge_gr", "notes"]
_LOAD_EXTRA_PROMPTS = {
    "bullet_type": "What bullet -- make and type?",
    "powder": "What powder are you running?",
    "powder_charge_gr": "What's the powder charge, in grains?",
    "notes": "Any notes to add?",
}

# Fields common to both optic types, plus the fields specific to each --
# magnification and focal plane are meaningless on a fixed-1x red dot, and
# a red dot's "reticle" is a dot/circle size in MOA, not a scope's
# crosshair pattern. _rifle_extra_fields() picks the right set once
# optic_type is known (see _RIFLE_REQUIRED above).
_RIFLE_EXTRA_FIELDS_COMMON = ["caliber", "barrel_length_in", "twist_rate", "reticle_unit",
                              "click_value_mrad", "scope_make", "scope_model", "has_suppressor"]
# reticle_unit asked BEFORE click_value_mrad, not the reverse (2026-09-07,
# confirmed live): click_value has to be precisely converted to true mrad
# when the reticle is MOA (see _normalize_click_value()), and that
# conversion needs to know the unit -- asking unit-then-value means the
# unit is already in the draft by the time click value is extracted,
# instead of relying on the shooter volunteering both at once in a
# single breath (which they may not).
_RIFLE_EXTRA_FIELDS_SCOPE = ["magnification", "objective_lens_mm", "focal_plane", "reticle_type"]
_RIFLE_EXTRA_FIELDS_RED_DOT = ["dot_size_moa", "reticle_type"]
_RIFLE_EXTRA_PROMPTS = {
    "caliber": "What caliber?",
    "barrel_length_in": "Barrel length, in inches?",
    "twist_rate": "What's the twist rate?",
    "click_value_mrad": "What's the click value?",
    "reticle_unit": "Is the reticle MRAD or MOA?",
    "scope_make": "What's the make?",
    "scope_model": "What's the model?",
    "has_suppressor": "Does this rifle run a suppressor?",
    "suppressor_type": "What type or brand -- or just describe it if there isn't one?",
    "magnification": "What magnification range?",
    "objective_lens_mm": "Objective lens size, in millimeters?",
    "focal_plane": "First or second focal plane?",
    "reticle_type": "What reticle type?",
    "dot_size_moa": "What size dot, in MOA?",
}


def _speak_field(field: str, value) -> str:
    """Natural-language framing for one field value in a spoken
    readout -- names what the number IS and its unit, rather than
    reading a bare digit string. Confirmed live (2026-09-06): the old
    behavior (_extras_summary() joining raw str(value)s with commas,
    "Also got: 5.7x28, 11.0, 1:16...") was genuinely impossible to
    parse by ear -- Rick's own example, a zero distance or scope height
    read back as something like "zero three six five" with no way to
    tell which field it belonged to or what unit it was in. Shared by
    _extras_summary() (setup interview readback) and
    _update_rifle_fields()'s own description, same root cause either
    place a raw field dict gets spoken back."""
    if field == "caliber":
        return f"caliber {value}"
    if field == "barrel_length_in":
        return f"{value:g} inch barrel"
    if field == "twist_rate":
        return f"twist rate {value}"
    if field == "click_value_mrad":
        return f"click value {value:g}"
    if field == "reticle_unit":
        return f"{value} reticle"
    if field == "scope_make":
        return f"made by {value}"
    if field == "scope_model":
        return f"model {value}"
    if field == "suppressor_type":
        return f"suppressor, {value}"
    if field == "magnification":
        return f"{value} magnification"
    if field == "objective_lens_mm":
        return f"{value:g} millimeter objective lens"
    if field == "focal_plane":
        return f"{value} focal plane"
    if field == "reticle_type":
        return f"reticle, {value}"
    if field == "dot_size_moa":
        return f"{value:g} M O A dot"
    if field == "bullet_type":
        return f"bullet, {value}"
    if field == "powder":
        return f"powder, {value}"
    if field == "powder_charge_gr":
        return f"{value:g} grain charge"
    if field == "notes":
        return f"note, {value}"
    # The load setup interview's own summary speaks these 5 required
    # fields directly, in one hardcoded sentence -- never through this
    # function, which is why they weren't here before. update_load_field
    # (2026-09-07) needs to speak back a correction to any of them too.
    if field == "bullet_weight_gr":
        return f"{value:g} grain bullet"
    if field == "bc":
        return f"ballistic coefficient {value:g}"
    if field == "drag_model":
        return f"{value} drag model"
    if field == "muzzle_velocity_fps":
        return f"{value:g} feet per second"
    if field == "zero_distance_yd":
        return f"zeroed at {value:g} yards"
    return f"{field.replace('_', ' ')} {value}"


def _rifle_extra_fields(optic_type: str, has_suppressor: bool = False) -> list[str]:
    # suppressor_type is only asked when has_suppressor is actually true --
    # tied to the rifle, not any one load (Addendum 36), and inserted right
    # after has_suppressor so the two questions stay adjacent in the
    # conversation rather than getting split apart by the optic questions.
    fields = list(_RIFLE_EXTRA_FIELDS_COMMON)
    if has_suppressor:
        fields.append("suppressor_type")
    fields += _RIFLE_EXTRA_FIELDS_RED_DOT if optic_type == "red_dot" else _RIFLE_EXTRA_FIELDS_SCOPE
    return fields

_SKIP_RE = re.compile(r"^(skip|none|n/?a|not sure|don.t know|no|nothing|pass)\b")

# Confirmed live (Addendum 28): "that is correct" -- a completely natural
# confirmation -- matched none of the old patterns (they only recognized
# "correct" as the FIRST word, and "that's right" as one specific literal
# phrase). It fell through to field extraction, found nothing, and got
# stuck in the generic "didn't catch that" retry loop with the setup
# session still open -- which looked exactly like a dead mic from the
# outside, even though this reproduces identically with plain text, no
# audio involved at all. Widened to an unanchored "correct"/"right"
# check (safe here specifically because this only runs while confirming
# a setup summary -- outside that state, `correct` is not treated as a
# universal yes). Checked AFTER negation, and negation itself is checked
# both anchored ("no, ...") and unanchored ("that's not right") so a
# rejection is never misread as a confirmation just because it contains
# the word "right" or "correct".
_CONFIRM_NO_RE = re.compile(r"^(no|nope|not (quite|right|correct)|wrong|incorrect)\b[,.]?\s*(.*)$")
_CONFIRM_YES_WORD_RE = re.compile(r"^(yes|yeah|yep|yup|confirm(ed)?|save( it)?|sounds good|good to go)\b")
# Separate from _CONFIRM_YES_WORD_RE above on purpose (2026-09-06, real
# bug confirmed live): that one's vocabulary is tuned for "do you want
# to SAVE this new profile" (setup/calibration confirmations), so
# "save"/"save it" is a real yes-word there but "delete"/"delete it" is
# not in its list at all. For "do you want to DELETE this", the single
# most natural word to say back is "delete" itself -- Rick said exactly
# that on a real delete confirmation and it fell through to the
# implicit-no branch, silently keeping the rifle with no indication
# anything had gone wrong. "Save" is deliberately NOT in this list --
# saying "save" to confirm a delete would be actively misleading.
_CONFIRM_DELETE_YES_RE = re.compile(
    r"^(yes|yeah|yep|yup|confirm(ed)?|delete( it)?|do it|go ahead|correct|right|"
    r"that.?s (correct|right)|that is (correct|right))\b"
)
# Anything in a delete confirmation that pulls the other way cancels it,
# even after a leading yes-word ("right, hold on", "yes -- no wait").
_DELETE_HESITATION_RE = re.compile(
    r"\b(no|nope|not|don.?t|do not|wait|hold on|hang on|stop|cancel|never ?mind|keep|wrong)\b"
)
# Taking an offered rifle name ("How about '338 24-inch'?") -- see
# _handle_setup_turn and the rename walk-through.
_NAME_OFFER_YES_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|ok(?:ay)?|sounds good|perfect|good|great|fine|"
    r"that works|that(?:'s| is) (?:fine|good|great|perfect|it)|do it|go ahead|correct|right|use (?:it|that))\b"
)
_NEGATED_CONFIRM_RE = re.compile(r"\b(not|isn.t|wasn.t|ain.t)\b[\w\s]{0,15}\b(correct|right)\b")

# Answering a "which one do you mean?" disambiguation prompt (switch_rifle/
# switch_load) by ordinal (2026-09-18, real range-log bug: "The second one"
# answering "That could be X, Y. Which one do you mean?" got dropped
# entirely -- the disambiguation question never recorded that it was
# waiting on an answer, so the next utterance was freshly classified from
# scratch and landed on an unrelated intent). Deliberately word-based, not
# digit-based ("first"/"1st", not a bare "1") and deliberately excludes
# "one"/"two"/"three" as bare number words -- "the one I usually use" is a
# plausible real answer that isn't an ordinal at all, and misreading it as
# "pick candidate #1" would be worse than not resolving it.
_ORDINAL_CHOICE_WORDS = {
    "first": 0, "1st": 0,
    "second": 1, "2nd": 1,
    "third": 2, "3rd": 2,
    "fourth": 3, "4th": 3,
}
_CANCEL_WORD_RE = re.compile(
    r"^(cancel|never ?mind|stop|abort|forget it|quit|exit|neither|none(?: of (?:them|those))?)\b"
)

# Real report, 2026-09-18 (Rick's own words: "wind doesn't update" and "I
# don't know she's actually hearing that"): the bare-yards fast path below
# fires the instant it sees "<N> yards" anywhere in the utterance and
# returns immediately -- so "1000 yards, wind, 10 miles an hour, four
# o'clock, get solution", said all in one breath (confirmed the natural
# way Rick actually talks to it), computed a solution using whatever wind
# was ALREADY set and never looked at the rest of the sentence at all.
# Reproduced live: identical windage with and without the wind clause
# present in the same utterance, versus a real change once wind was set
# as its own separate command first. _EMBEDDED_WIND_RE pulls a wind
# clause out of a longer utterance -- deliberately looser than
# _set_wind's own exact "set wind X mph from Y o'clock" fast path (that
# one still exists, unchanged, for saying wind on its own): natural
# units ("miles an hour" as well as "mph") and a spoken clock word
# ("four o'clock", not just a digit), with a short, bounded run of
# words/punctuation allowed between the pieces so "wind, 10 miles an
# hour, four o'clock" and "wind 10 mph from 4 o'clock" both match.
_CLOCK_WORD_TO_HOUR = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}
_EMBEDDED_WIND_RE = re.compile(
    r"\bwind\b.{0,10}?(\d+\.?\d*)\s*(?:mph|miles?(?:\s+per|\s+an)\s+hour)"
    r".{0,20}?(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s*o.?clock\b"
)
# Stripped from a disambiguation answer before word-overlap scoring
# (_resolve_pending_choice) -- words a real spoken answer naturally
# carries ("the Wylde one") that are never themselves the distinctive
# word telling two candidates apart. Deliberately a different, smaller
# list than profiles.py's _QUERY_FILLER_WORDS: that one strips "one"
# too, correct for full-catalog search but wrong here -- "one" is
# handled by the earlier ordinal check instead, so leaving it out here
# would make a plain "one" itself an (empty, harmless) token, not a bug,
# but keeping this list separate avoids coupling to a filler set tuned
# for a different matching strategy.
_DISAMBIGUATION_FILLER_WORDS = {"the", "a", "an", "it", "this", "that", "one"}
# See _resolve_pending_choice(): a unit word or bare number is too common to
# count as real evidence of which candidate an answer meant on its own.
_WEAK_EVIDENCE_WORDS = {
    "in", "inch", "inches", "mm", "cm", "yd", "yds", "yard", "yards",
    "ft", "feet", "gr", "grain", "grains", "mph", "fps", "x",
}

_CALIBRATION_WORD_RE = re.compile(r"\bcalibrat(?:e|ion)\b|\bchrono(?:graph)?\b")
# How far into the utterance "calibrate"/"chronograph" has to appear to
# count as an actual command, not just a mention. Found live (2026-09-07):
# a long vocabulary-recitation utterance ("MOA, MRAD, elevation, windage,
# zero, drag coefficient, chronograph, calibers like...") named
# "chronograph" as one term among many, deep in the sentence, and this
# accidentally started a real calibration session -- twice in the same
# range session. A bare substring search has no way to tell "start
# calibration" (trigger word in the first couple words, an unmistakable
# command) from a long list that happens to mention the word once. Every
# real command phrasing for this puts the trigger word within the first
# ~30 characters ("start calibration", "let's chrono this load", "time to
# calibrate"); a recitation or aside puts it much deeper. Not a perfect
# discriminator -- just the actual failure mode observed, closed without
# narrowing what genuine commands this still catches.
_CALIBRATION_TRIGGER_MAX_POS = 30


def _looks_like_calibration_command(low: str) -> bool:
    m = _CALIBRATION_WORD_RE.search(low)
    return m is not None and m.start() < _CALIBRATION_TRIGGER_MAX_POS


# "I'm done with the current thing," anywhere in the utterance, not
# anchored to the start -- see _requests_different_top_level_task()'s use
# of this for why an unanchored, broad check matters here specifically
# ("That's all, finish shooting." doesn't start with "finish", so the
# calibration-end regex that used to require it at the very start
# (^(end calibration|...)) never matched it either).
_DONE_SIGNAL_RE = re.compile(
    r"\b(end calibration|we.re done|that.s (all|it|enough|good)|finish(ed)?|done|stop( there)?|wrap.*up)\b"
)

# Confirmed live (Addendum 11): asked something that isn't an answer to
# the current field (e.g. "what caliber", said while scope height was
# being asked), the extractor can hallucinate a placeholder value like
# "<UNKNOWN>" instead of just omitting the field -- which then overwrites
# a real value already in the draft with garbage, silently corrupting
# data, and *also* defeats the no-progress failure counter above (the
# draft dict genuinely changed, so it looks like progress every turn even
# though the same required field keeps going unanswered forever). Filtered
# out here so a hallucinated placeholder is never treated as a real value.
_PLACEHOLDER_RE = re.compile(
    r"^(unknown|n/?a|none|null|undefined|not specified|not given|not sure|unspecified)$"
    r"|^[<\[].*[>\]]$",
    re.IGNORECASE,
)


def _is_real_value(value) -> bool:
    if value in (None, ""):
        return False
    return not (isinstance(value, str) and _PLACEHOLDER_RE.match(value.strip()))


def _normalize_click_value(fields: dict, effective_reticle_unit: str) -> dict:
    """Renames the LLM-facing 'click_value' (a raw, unit-ambiguous number,
    exactly as the shooter stated it -- see click_value's own tool-schema
    description in intent.py) to the Rifle dataclass's actual
    'click_value_mrad' field, converting precisely via units.moa_to_mrad()
    when the reticle is MOA. This conversion must happen here, in
    deterministic code, never left to the LLM extraction itself --
    confirmed live (2026-09-07): asked to save "point one MOA" as a
    click value, free-form extraction produced 0.2957 instead of the
    correct ~0.02909, an error large enough to make every future dial
    recommendation on that rifle wrong. click_value_mrad feeds directly
    into mrad_to_clicks() for every solution's turret guidance, so this
    has to be exact, not approximate.

    `effective_reticle_unit` is the caller's best knowledge of which unit
    the click value was actually stated in -- the reticle_unit given in
    this SAME turn if there is one, otherwise whatever was already known
    (a previous setup turn's draft, or the rifle's own saved value for a
    one-shot correction), defaulting to MRAD (Rifle's own dataclass
    default) if genuinely never stated."""
    if "click_value" not in fields:
        return fields
    fields = dict(fields)
    raw = fields.pop("click_value")
    fields["click_value_mrad"] = moa_to_mrad(raw) if effective_reticle_unit == "MOA" else raw
    return fields

# A modal setup/calibration session used to stay open indefinitely on
# repeated "didn't catch that" turns -- reasonable for one bad mic pickup,
# but with no cap it could spin forever on wind noise, silence, or a
# transcription hiccup, re-asking the same question every few seconds with
# no way out except closing the app (confirmed live, Addendum 11: a
# consecutive-failure loop that even ignored disabling voice, because the
# frontend loop had no independent way to know the session was stuck vs.
# genuinely still making progress). Auto-cancelling after a few consecutive
# failures gives the loop a guaranteed exit regardless of what the
# frontend does.
_MAX_FAILED_ATTEMPTS = 3

# Root-caused live: a modal session left open (abandoned mid-interview, a
# forgotten test call against the shared production instance, an app
# closed without saying "cancel") sits there indefinitely -- unlike
# _MAX_FAILED_ATTEMPTS above, which only fires on repeated failed turns
# *within* an active back-and-forth, an abandoned session with zero
# further turns never increments that counter at all. It just waits,
# silently, until some completely unrelated later utterance arrives and
# gets swallowed as if it were an answer to a session the shooter has
# long since forgotten about -- confirmed live: "add a new rifle" (heard
# correctly, verbatim, by STT) was answered as a shot-velocity reading
# inside a stale calibration session instead of starting a new rifle
# setup, because that old session was still technically "active". Any
# session (setup, calibration, or a pending delete confirmation) idle
# longer than this is treated as abandoned and cleared before the
# current utterance is processed, rather than silently absorbing it.
_SESSION_STALE_SECONDS = 300

# Equipment check (2026-11-16): "Ballistica, equipment check" -- a preflight
# checklist at the range. See _start_equipment_check().
# Correcting a speed from where the hits landed (2026-11-16): "at 600 yards
# I needed 4.2 mils", "my hits at 500 took 11 clicks", "true the velocity,
# 800 yards, 6.1 mils". A range AND an elevation in mils / MOA / clicks, plus
# a word saying it's what actually happened -- never a windage figure.
_HITS_WORD_RE = re.compile(
    r"\b(?:hit|hits|hitting|impacts?|took|needed|dialed|dialled|held|true|truing|trued|correct(?:ed)?)\b"
)
_HITS_RANGE_RE = re.compile(r"\b(\d{2,4})\s*(?:yards?|yds?)\b")
_HITS_ELEV_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(mils?|mrad|moa|m\.?\s?o\.?\s?a\b\.?|clicks?)")

# Renaming rifles (2026-11-16): all of them, one at a time, or the active one.
_RENAME_ALL_RE = re.compile(
    r"\b(?:rename|re-name)\s+(?:all\s+(?:of\s+)?)?(?:my|the)\s+rifles\b|\brename\s+all\s+(?:the\s+|my\s+)?rifles\b"
    r"|\b(?:tidy|clean|fix)\s+up\s+(?:my\s+|the\s+)?rifle\s+names\b"
)
_RENAME_ONE_RE = re.compile(
    r"\b(?:rename|re-name|change the name of)\s+(?:this|the|my|the current|current)\s+rifle\b"
    r"(?:\s+(?:to|as)\s+(.+))?",
    re.IGNORECASE,
)
# A rifle named outright (2026-11-24): "rename my 6mm ARC to ARC 18 inch
# Bergara", "change the name of the Tikka". Checked after the two above, so
# "rename this rifle" and "rename my rifles" keep their own meaning.
_RENAME_NAMED_RE = re.compile(
    r"\b(?:rename|re-name|change the name of)\s+(.+?)[\s.!?]*$", re.IGNORECASE,
)
_RENAME_TO_RE = re.compile(r"\s+(?:to|as)\s+", re.IGNORECASE)
# Other ways of saying it, rewritten to "rename ..." before the two patterns
# above are tried (2026-11-24, Rick's first live try: "change my rifle name"
# and the like went to the model, which has no rename and said it couldn't).
_RENAME_REWRITES = (
    # "change my rifle name to X", "update the rifle's name"
    (re.compile(r"\b(?:change|update|edit|fix|set)\s+(?:my\s+|the\s+)?(?:rifle|gun)(?:'s|s)?\s+name\b",
                re.IGNORECASE), "rename this rifle"),
    # "change name" / "change the name" with nothing after: the current rifle
    (re.compile(r"\b(?:change|update|edit|fix)\s+(?:the\s+|my\s+)?name[\s.!?]*$", re.IGNORECASE),
     "rename this rifle"),
    # "change the name on my Tikka", "change name of the Tikka", and live
    # 2026-11-24: "change the name 5.7x28"
    (re.compile(r"\b(?:change|update|edit|fix)\s+(?:the\s+)?name\s+(?:(?:of|on|for)\s+)?", re.IGNORECASE),
     "rename "),
    # "change my 6mm ARC's name to X"
    (re.compile(r"\b(?:change|update|edit|fix)\s+(?:my\s+|the\s+)?(.+?)'s\s+name\b", re.IGNORECASE),
     r"rename \1"),
)
_MILLIMETER_RE = re.compile(r"(\d)\s*millimet(?:er|re)s?\b", re.IGNORECASE)
# Asking to hear the question again, mid-rename.
_RENAME_REPEAT_RE = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:please\s+)?(?:repeat(?: that| it| yourself)?|"
    r"say (?:that|it) again|come again|pardon(?: me)?|sorry|what was that|what did you say|huh|what)"
    r"(?:\s+please)?[\s?.!]*$"
)
# A question isn't a name.
_RENAME_QUESTION_RE = re.compile(
    r"^(?:.*\?\s*$|(?:what|why|how|who|where|when|can|could|would|will|do|does|did|is|are)\b)",
    re.IGNORECASE,
)


def _spoken_name(text: str) -> str:
    """A new rifle name as said: 'call it ARC eighteen inch Bergara' ->
    'ARC 18 inch Bergara'."""
    return clean_spoken_name(_MILLIMETER_RE.sub(r"\1mm", _spoken_numbers(text or "")))
# Asking for a name ("what should I call it?", "suggest a name").
_NAME_HELP_RE = re.compile(
    r"\b(?:suggest(?:ion)?s?|recommend\w*|any ideas|what should i (?:call|name)|"
    r"how should i (?:call|name)|naming (?:scheme|convention)|help me (?:name|pick)|"
    r"what(?:'?s| is| would be) a good name|give me a name|got a name)\b",
    re.IGNORECASE,
)
# Taking the caliber-barrel-maker name offered beside his own.
_TAKE_SCHEME_RE = re.compile(
    r"\b(?:yours|your (?:one|name|suggestion|idea|way)|the suggestion|(?:the )?second(?: one)?|"
    r"the other(?: one)?|the caliber one|that scheme)\b"
)
_EQUIPMENT_CHECK_RE = re.compile(r"\bequipment\s*check\b|\bpre-?\s*flight\b|\bgear\s*check\b")
# Getting out of it: a cancel word on its own, or "stop the (equipment) check".
_EQUIPMENT_STOP_RE = re.compile(
    r"^(?:cancel|never ?mind|stop|abort|forget it|quit|exit)\b[\s.!,]*(?:the )?(?:equipment )?(?:check)?[\s.!]*$"
    r"|\b(?:stop|cancel|end|abort|quit)\b.*\bcheck\b"
)
# During focus coaching: move on without a sharper picture.
_FOCUS_SKIP_RE = re.compile(r"\b(?:good enough|skip|move on|leave it|that'?s (?:fine|good|okay)|it'?s (?:fine|good)|"
                            r"next|carry on|forget (?:the )?focus)\b")
_FOCUS_MAX_TRIES = 8
# "Right?" answered with "right" / "that's it" / "correct".
_RIGHT_YES_RE = re.compile(r"^(?:right|correct|that'?s (?:it|right|the one|correct)|affirmative|you got it)\b")
_FOCUS_CHANGE = 0.02   # rig.FOCUS_CHANGE: a smaller change in blur is within the frame-to-frame wander


def _has_ordinal(text: str) -> bool:
    """'the second one' -- only an answer when a list was actually read."""
    low = text.lower()
    return any(re.search(rf"\b{w}\b", low) for w in _ORDINAL_CHOICE_WORDS)


def _spoken_join(items: list[str], last_word: str = "and") -> str:
    """'a', 'a and b', 'a, b and c' -- for speech."""
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" {last_word} " + items[-1]

# How many recent user/assistant exchanges the open-ended conversational
# path (extract_intent's "converse" result) carries forward as context --
# bounds token cost per call rather than growing for the whole session;
# ordinary ballistics commands don't touch this at all (see
# BallisticaCLI._chat_history).
_CHAT_HISTORY_MAX_TURNS = 6

# Session Mode tracker (component 2, 2026-09-19). A range day is far longer
# than a modal setup/calibration flow, so the log gets its own, much longer
# staleness window -- but not unbounded: readings from an abandoned session
# days ago must never be offered up to save against today's loads.
_SESSION_LOG_STALE_SECONDS = 12 * 3600
# A muzzle velocity is only worth saving from a real string, not one
# stray reading -- same spirit as calibration wanting several shots.
_MIN_READINGS_TO_SAVE = 3
# A correction that points at a reading other than the most recent one
# ("that first one was 1152"). Only the last reading can be corrected, and
# the model was confirmed live (2026-09-19) to map such a sentence onto
# "replace the last reading" anyway despite being told not to -- so the
# refusal is enforced here in code, not left to the prompt.
_EARLIER_READING_REF_RE = re.compile(
    r"\b(first|second|third|fourth|fifth|sixth|earlier|before that|previous(?:ly)?|prior|"
    r"(?:one|two|three|four|five|six) (?:shots?|readings?|ones?) (?:ago|back)|\d+(?:st|nd|rd|th))\b"
)
# Sanity bounds on a spoken chronograph reading (fps). A transcription
# slip ("eleven fifty" -> 11.50, "1150" -> 150) must never reach the log
# as if it were real data.
_MIN_PLAUSIBLE_FPS = 400.0
_MAX_PLAUSIBLE_FPS = 5000.0

# --- Fixes from Rick's real 2026-09-23 range-style test log -------------
# Thousands separators: speech-to-text writes "1,000 yards" and "2,750". A
# bare regex then read "000 yards" as a zero-yard solution, and would read
# "2,750" as a 750 fps shot. Only a 1-3 digit group followed by comma-plus-
# exactly-three-digit groups counts, so "1150, 1162" (a list) and "1150,1162"
# are left alone.
_THOUSANDS_COMMA_RE = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?!\d)")


def _normalize_spoken_numbers(text: str) -> str:
    return _THOUSANDS_COMMA_RE.sub(lambda m: m.group().replace(",", ""), text)


# Plausible ranges for the numeric setup fields (min, max, unit words). A
# speech-to-text slip must never become saved data: "one oh seven" came back
# as "1.07" and a 1.07-grain bullet was saved. Deliberately wide -- these
# catch a mis-transcription, not an unusual load (a 17 gr .17 HMR bullet and
# a 750 gr .50 BMG bullet both pass).
_SETUP_BOUNDS = {
    "bullet_weight_gr": (10.0, 1000.0, "grains", "a bullet weight"),
    "muzzle_velocity_fps": (300.0, 5000.0, "feet per second", "a muzzle velocity"),
    "bc": (0.03, 1.5, "", "a ballistic coefficient"),
    "zero_distance_yd": (5.0, 2000.0, "yards", "a zero distance"),
    "powder_charge_gr": (0.2, 400.0, "grains", "a powder charge"),
    "scope_height_in": (0.3, 8.0, "inches", "a scope height"),
    "barrel_length_in": (2.0, 50.0, "inches", "a barrel length"),
}


def _out_of_range(fields: dict) -> list[str]:
    """Spoken descriptions of any numeric field outside _SETUP_BOUNDS."""
    problems = []
    for name, value in fields.items():
        bounds = _SETUP_BOUNDS.get(name)
        if bounds is None or not _is_real_value(value):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        low, high, unit, label = bounds
        if not (low <= number <= high):
            problems.append(f"{number:g} {unit}".strip() + f" doesn't sound like {label}")
    return problems


# Backing out of a setup: "delete that load and let's start over", "cancel
# it". The old anchored regex only caught an utterance that STARTED with
# cancel/never mind/stop, so at the "Sound right?" step three natural ways of
# saying it fell through to a field answer and hit the three-strikes stop.
# Capped at a short utterance so a long answer that merely mentions one of
# these words (a note about a load) is never mistaken for it.
_SETUP_RESTART_RE = re.compile(r"\b(start over|start again|begin again|from scratch|redo (?:it|this|that))\b")
_SETUP_ABANDON_RE = re.compile(
    r"\b(cancel(?: it| that| this)?|scrap(?: it| that| this)?|delete (?:that|this|it)|"
    r"throw (?:that|this|it) (?:out|away)|forget (?:that|this|it)|never ?mind|abort)\b"
)
_SETUP_NEW_SAME_KIND_RE = re.compile(r"^(?:let's |lets |okay |ok )?(?:do |start |make )?(?:a |another )?new (load|rifle)\b")
_SETUP_BACKOUT_MAX_WORDS = 9

# The house style is plain ASCII (the reply is spoken and shown); the model
# still slips in em dashes and curly quotes, which show up as garbage in
# logs and can be read oddly by text-to-speech.
_ASCII_SPEECH_MAP = str.maketrans({
    "\u2014": " -- ", "\u2013": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...",
})


def _ascii_speech(text: str) -> str:
    return re.sub(r" {2,}", " ", text.translate(_ASCII_SPEECH_MAP))


# A calibration reading that's really a distance ("distance 400 yards").
_DISTANCE_MENTION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:yd|yds|yards?)\b|\b(?:distance|range)\b")
# A saved velocity average this spread out (as a share of the average) is
# almost certainly a bad reading in the set, not real dispersion -- real
# strings run a few percent at most.
_MAX_TRUSTED_SPREAD_FRACTION = 0.25
# Sanity bounds on spoken wind and conditions -- same ranges api.py's
# WindIn/AtmosphereIn enforce for the web form.
_MAX_WIND_MPH = 150.0
_CONDITION_BOUNDS = {
    "temp_f": (-80.0, 150.0, "a temperature"),
    "pressure_inhg": (5.0, 35.0, "a pressure in inches of mercury"),
    "altitude_ft": (-2000.0, 30000.0, "an altitude"),
    "humidity_pct": (0.0, 100.0, "a humidity"),
}
# Muzzle Mach above which a load counts as a supersonic one for the
# transonic heads-up in _drop_at().
_SUPERSONIC_LOAD_MACH = 1.1
_WARN_SPREAD_FRACTION = 0.05


class _SessionLog:
    """Session Mode's running record of a range session: which rifle/load
    is in focus and every chronograph reading logged against a rifle+load
    pairing, in order. Nothing here touches a saved load's velocity --
    that only happens via an explicit, confirmed "save velocities" (see
    BallisticaCLI._request_save_session_velocities), for the same reason
    calibration confirms before saving: a misheard number is a silent,
    hard-to-notice data corruption. Round-trips through to_dict()/
    from_dict() like the setup/calibration sessions."""

    def __init__(self) -> None:
        self.readings: list[dict] = []  # {"rifle": str, "load": str, "fps": float}, in order logged
        # Readings stated in the same breath as an ambiguous rifle/load
        # ("the 300 blackout, 1150, 1162" with two matching rifles) --
        # held here, not dropped and not guessed onto a pairing, until the
        # disambiguation answer says which one they belong to.
        self.unassigned: list[float] = []
        self.unassigned_at = 0.0
        self.started_at = time.time()
        self.last_activity = time.time()

    def to_dict(self) -> dict:
        return {
            "readings": self.readings, "unassigned": self.unassigned,
            "unassigned_at": self.unassigned_at,
            "started_at": self.started_at, "last_activity": self.last_activity,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "_SessionLog":
        log = cls()
        log.readings = data.get("readings") or []
        log.unassigned = data.get("unassigned") or []
        log.unassigned_at = data.get("unassigned_at", 0.0)
        log.started_at = data.get("started_at", log.started_at)
        log.last_activity = data.get("last_activity", log.last_activity)
        return log

    def hold(self, velocities: list[float]) -> None:
        self.unassigned.extend(velocities)
        self.unassigned_at = time.time()

    def grouped(self) -> dict[tuple[str, str], list[float]]:
        groups: dict[tuple[str, str], list[float]] = {}
        for r in self.readings:
            groups.setdefault((r["rifle"], r["load"]), []).append(r["fps"])
        return groups


class _SetupSession:
    """In-progress voice interview for a new load or rifle -- nothing's
    written to the store until the shooter confirms. Lives purely in
    memory for the single-tenant CLI/REPL; the multi-tenant /v2 voice
    endpoint (api.py) instead round-trips this through
    to_dict()/from_dict() into conversation_state.state_json on every
    turn, so it survives across the stateless-per-request API model
    (and any restart in between) instead of needing a kept-alive
    per-user object in server memory."""

    def __init__(self, kind: str) -> None:
        self.kind = kind  # "load" or "rifle"
        self.draft: dict = {}
        self.skipped: set = set()
        self.confirming = False
        self.failed_attempts = 0
        self.last_activity = time.time()

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "draft": self.draft, "skipped": sorted(self.skipped),
            "confirming": self.confirming, "failed_attempts": self.failed_attempts,
            "last_activity": self.last_activity,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "_SetupSession":
        session = cls(data["kind"])
        session.draft = data["draft"]
        session.skipped = set(data["skipped"])
        session.confirming = data["confirming"]
        session.failed_attempts = data["failed_attempts"]
        session.last_activity = data["last_activity"]
        return session


class _CalibrationSession:
    """In-progress chronograph calibration for one load: a running list of
    shot velocities, accumulated live as they're read off. Nothing is
    written back to the load's muzzle_velocity_fps until the shooter ends
    the session and confirms -- matches _SetupSession's don't-save-until-
    confirmed pattern, for the same reason (a misheard number here is a
    silent, hard-to-notice data corruption, not just an annoyance). Same
    to_dict()/from_dict() round-trip purpose as _SetupSession above."""

    def __init__(self, rifle_name: str, load_name: str) -> None:
        self.rifle_name = rifle_name
        self.load_name = load_name
        self.shots: list[float] = []
        self.confirming = False
        self.failed_attempts = 0
        self.last_activity = time.time()

    def to_dict(self) -> dict:
        return {
            "rifle_name": self.rifle_name, "load_name": self.load_name, "shots": self.shots,
            "confirming": self.confirming, "failed_attempts": self.failed_attempts,
            "last_activity": self.last_activity,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "_CalibrationSession":
        session = cls(data["rifle_name"], data["load_name"])
        session.shots = data["shots"]
        session.confirming = data["confirming"]
        session.failed_attempts = data["failed_attempts"]
        session.last_activity = data["last_activity"]
        return session


def bootstrap_default_profile(store: ProfileStore) -> None:
    """Preloads Rick's validation test case: 5.56/.223 Wylde 20in Faxon,
    77gr SMK, two H335 candidate loads, 36yd near-zero.

    BC is Sierra's own published figure for stock #9377 (77gr HPBT
    MatchKing): .362 for the 1700-3000 fps band, which covers both
    loads' muzzle velocities (cross-checked directly against Sierra's
    published ballistic coefficient table -- Sierra publishes this
    bullet as G1 only, no G7 figure). A chronograph-measured or
    Doppler-derived BC (or a proper G7 figure from Litz/Applied
    Ballistics, since G7 tends to track boat-tail match bullets more
    consistently across the transonic band) would be a meaningful
    upgrade once Rick has that data -- update_load_velocity() and the
    Load fields make that a one-line change, no need to touch anything
    else.
    """
    rifle = Rifle(
        name="AR-15 20in Faxon",
        scope_height_in=2.5,
        caliber=".223 Wylde",
        barrel_length_in=20.0,
        twist_rate="1:7",
        click_value_mrad=0.1,
    )
    rifle.add_load(Load(
        name="21.0gr H335", bullet_weight_gr=77, bc=0.362, drag_model="G1",
        muzzle_velocity_fps=2422, zero_distance_yd=36,
        bullet_type="77gr Sierra MatchKing (SMK)", powder="H335",
        powder_charge_gr=21.0,
        notes="Sierra book BC (G1, 1700-3000fps band); velocity is a book estimate pending chrono data",
    ), make_active=False)
    rifle.add_load(Load(
        name="23.5gr H335", bullet_weight_gr=77, bc=0.362, drag_model="G1",
        muzzle_velocity_fps=2766, zero_distance_yd=36,
        bullet_type="77gr Sierra MatchKing (SMK)", powder="H335",
        powder_charge_gr=23.5,
        notes="Sierra book BC (G1, 1700-3000fps band); pending pressure verification",
    ), make_active=True)
    store.add_rifle(rifle)
    store.save()


class BallisticaCLI:
    def __init__(self, store: ProfileStore) -> None:
        self.store = store
        self.atmosphere: AtmosphereConditions = STANDARD_ATMOSPHERE
        self.wind = WindCondition()
        self._last_solution: dict | None = None
        self._setup: _SetupSession | None = None
        self._calibration: _CalibrationSession | None = None
        self._pending_delete: str | None = None
        # Set alongside _pending_delete when the thing awaiting a yes is
        # one LOAD on that rifle rather than the whole rifle.
        self._pending_delete_load: str | None = None
        self._pending_delete_at: float = 0.0
        # Disambiguation gates for switch_rifle/switch_load (2026-09-18,
        # real range-log bug -- see _ORDINAL_CHOICE_WORDS above): "That
        # could be X, Y. Which one do you mean?" used to ask its question
        # and then forget it ever asked, so the next utterance -- even a
        # direct answer like "the second one" -- got freshly classified
        # from scratch instead of resolved against the candidates just
        # offered. Same pending-gate shape as _pending_delete above, just
        # N-way instead of yes/no: holds the exact candidate name list so
        # the very next turn is checked against it first.
        self._pending_rifle_switch: list[str] | None = None
        self._pending_rifle_switch_at: float = 0.0
        self._pending_load_switch: list[str] | None = None
        self._pending_load_switch_at: float = 0.0
        # Confirmation gate before a calibration session actually starts
        # (2026-09-06, range retest): start_calibration is one of several
        # tools the LLM can call via tool_choice="auto" alongside ordinary
        # conversation/wind/conditions handling, and a wind-adjustment
        # utterance mid-solution was confirmed live to occasionally
        # misfire into it -- once started, calibration is modal (every
        # later utterance becomes a shot reading unless it happens to
        # contain an exact interrupt word), so an accidental entry here
        # is far more disruptive than an accidental entry to most other
        # tools. The deterministic fast-path regex in handle() ("start
        # calibration", "let's chrono this") is already unambiguous and
        # starts immediately, unchanged -- this gate applies only to the
        # LLM-dispatched path (_request_start_calibration(), used by
        # _dispatch_intent), which asks first instead of committing.
        self._pending_calibration_start: bool = False
        self._pending_calibration_start_at: float = 0.0
        # Same confirmation gate, extended to setup (2026-09-06, Rick's
        # own follow-up ask): start_load_setup/start_rifle_setup are
        # LLM-dispatched exactly like start_calibration was, with the
        # same tool_choice="auto" risk of an unrelated utterance getting
        # classified into one of them. A guided setup interview is just
        # as modal as calibration once running (every utterance becomes
        # a field answer). Stores kind ("load"/"rifle") and the original
        # triggering text so field pre-fill (extract_setup_fields) can
        # still run once confirmed, exactly as it would have immediately
        # under the old unconfirmed path -- deferred until confirmation
        # rather than done speculatively before knowing this is really
        # wanted. The deterministic fast-path regex in handle() ("let's
        # set up a new load/rifle") is already unambiguous and still
        # starts immediately, unchanged -- this gate applies only to the
        # LLM-dispatched path.
        self._pending_setup_kind: str | None = None
        self._pending_setup_text: str = ""
        self._pending_setup_at: float = 0.0
        # Set True by whichever handler produces a dense numeric readout
        # this turn (drop-at-range, repeat, table, spread-zero, incline
        # angle) -- api.py reads this right after handle() returns so
        # the frontend knows to keep TTS at the slower, careful pace
        # ONLY for that reply, not for every reply (2026-09-06: general
        # conversation had been dragged down to the same slow pace as
        # numeric readouts, which is what the pace was ever slowed down
        # for in the first place -- Rick's own read, "she sounds drunk,
        # drugged, or a robot" for ordinary chat). Reset at the top of
        # every handle() call, not sticky across turns.
        self._last_reply_is_readout = False
        # Which tool/path actually handled this turn -- see handle()'s
        # own comment. Purely diagnostic (api.py's per-turn debug log),
        # never round-tripped through hydrate/dehydrate; read once, right
        # after handle() returns, same request.
        self._last_tool_name: str = ""
        # Rolling short-term memory for genuine open-ended conversation
        # (2026-09-05) -- NOT populated by ordinary ballistics commands
        # (switch rifle, drop-at-range, etc.), only by "converse" turns,
        # so a follow-up like "is that safe to bump up" can resolve what
        # "that" refers to without every terse command bloating the
        # context sent to the LLM on every single turn.
        self._chat_history: list[dict] = []
        # Session Mode tracker (component 2). _session_mode is set per
        # request by api.py from the frontend's own Session Mode flag (the
        # backend otherwise has no idea whether a turn came from Session
        # Mode) -- it only gates whether the observation tool is offered to
        # the LLM. _session_log persists across requests via
        # hydrate/dehydrate and deliberately outlives Session Mode itself,
        # so unsaved readings survive until explicitly saved or stale.
        self._session_mode: bool = False
        self._session_log: _SessionLog | None = None
        # Confirmation gate for "save velocities": the exact per-pairing
        # averages about to be written, held until the shooter says yes.
        self._pending_session_save: list[dict] | None = None
        self._pending_session_save_at: float = 0.0
        # The equipment check in progress (a JSON-safe dict, see
        # _start_equipment_check), or None.
        self._equipment_check: dict | None = None
        # The rifle rename walk-through in progress (see _start_rename), or None.
        self._rename: dict | None = None
        # A speed worked out from where the hits landed, waiting on a yes
        # (see _request_true_velocity): {rifle, load, fps, said, range_yd, at}.
        self._pending_true_velocity: dict | None = None
        # The camera phone link (rig.CameraLink), set per request by api.py;
        # None when there is no link at all (the command-line app).
        self._camera = None

    # ------------------------------------------------------------------
    # Conversation state that outlives one request.
    #
    # The API builds a brand new BallisticaCLI for every request, so anything
    # that has to survive from one voice turn to the next must go through
    # to_state()/load_state() below (api.py stores the dict in the user's
    # conversation_state row). This used to live in api.py, a file away from
    # the attributes it covered, and things got missed one at a time: wind
    # and atmosphere (2026-09-06), the confirmation gates (2026-09-06 and
    # 2026-09-18), and the last solution, which left "repeat" broken over
    # the API until 2026-11-14.
    #
    # EVERY attribute set in __init__ must be named in exactly one of the two
    # sets below. tests/test_cli_state.py fails if one isn't -- so adding an
    # attribute forces the question "does this need to survive a request?"
    # instead of leaving it to be found at the range.
    _PERSISTED_ATTRS = frozenset({
        "atmosphere", "wind", "_last_solution", "_setup", "_calibration",
        "_pending_delete", "_pending_delete_load", "_pending_delete_at",
        "_pending_rifle_switch", "_pending_rifle_switch_at",
        "_pending_load_switch", "_pending_load_switch_at",
        "_pending_calibration_start", "_pending_calibration_start_at",
        "_pending_setup_kind", "_pending_setup_text", "_pending_setup_at",
        "_chat_history", "_session_log",
        "_pending_session_save", "_pending_session_save_at",
        "_equipment_check", "_rename", "_pending_true_velocity",
    })
    _REQUEST_ONLY_ATTRS = frozenset({
        "store",                   # rebuilt per request from the database
        "_session_mode",           # sent by the frontend on every request
        "_last_reply_is_readout",  # describes this turn's reply only
        "_last_tool_name",         # describes this turn's routing only
        "_camera",                 # the camera phone link, set per request by api.py
    })

    def to_state(self) -> dict:
        """Everything in _PERSISTED_ATTRS as a JSON-safe dict. The key names
        and shapes are what is already stored for existing users -- change
        them only together with load_state()."""
        return {
            "setup": self._setup.to_dict() if self._setup else None,
            "calibration": self._calibration.to_dict() if self._calibration else None,
            "pending_delete": (
                {"rifle_name": self._pending_delete, "load_name": self._pending_delete_load,
                 "at": self._pending_delete_at}
                if self._pending_delete else None
            ),
            "pending_calibration_start": (
                {"at": self._pending_calibration_start_at} if self._pending_calibration_start else None
            ),
            "pending_setup": (
                {"kind": self._pending_setup_kind, "text": self._pending_setup_text,
                 "at": self._pending_setup_at}
                if self._pending_setup_kind else None
            ),
            "pending_rifle_switch": (
                {"candidates": self._pending_rifle_switch, "at": self._pending_rifle_switch_at}
                if self._pending_rifle_switch else None
            ),
            "pending_load_switch": (
                {"candidates": self._pending_load_switch, "at": self._pending_load_switch_at}
                if self._pending_load_switch else None
            ),
            "chat_history": self._chat_history,
            "last_solution": self._last_solution,
            "session_log": self._session_log.to_dict() if self._session_log else None,
            "pending_session_save": (
                {"entries": self._pending_session_save, "at": self._pending_session_save_at}
                if self._pending_session_save else None
            ),
            "atmosphere": dataclasses.asdict(self.atmosphere),
            "wind": dataclasses.asdict(self.wind),
            "equipment_check": self._equipment_check,
            "rename": self._rename,
            "pending_true_velocity": self._pending_true_velocity,
        }

    def load_state(self, state: dict) -> None:
        """Inverse of to_state(). A missing key means "nothing pending" (or,
        for atmosphere and wind, "leave the default"), so an empty dict --
        a brand new account -- is valid."""
        self._setup = _SetupSession.from_dict(state["setup"]) if state.get("setup") else None
        self._calibration = (
            _CalibrationSession.from_dict(state["calibration"]) if state.get("calibration") else None
        )
        pending = state.get("pending_delete")
        self._pending_delete = pending["rifle_name"] if pending else None
        self._pending_delete_load = pending.get("load_name") if pending else None
        self._pending_delete_at = pending["at"] if pending else 0.0
        pending = state.get("pending_calibration_start")
        self._pending_calibration_start = bool(pending)
        self._pending_calibration_start_at = pending["at"] if pending else 0.0
        # Carries the original triggering text too: field pre-fill is
        # deferred until the "yes" turn, which is a different request.
        pending = state.get("pending_setup")
        self._pending_setup_kind = pending["kind"] if pending else None
        self._pending_setup_text = pending["text"] if pending else ""
        self._pending_setup_at = pending["at"] if pending else 0.0
        pending = state.get("pending_rifle_switch")
        self._pending_rifle_switch = pending["candidates"] if pending else None
        self._pending_rifle_switch_at = pending["at"] if pending else 0.0
        pending = state.get("pending_load_switch")
        self._pending_load_switch = pending["candidates"] if pending else None
        self._pending_load_switch_at = pending["at"] if pending else 0.0
        self._chat_history = state.get("chat_history") or []
        self._last_solution = state.get("last_solution") or None
        # The readings log deliberately outlives Session Mode itself, so
        # unsaved readings stay saveable afterward.
        session_log = state.get("session_log")
        self._session_log = _SessionLog.from_dict(session_log) if session_log else None
        pending = state.get("pending_session_save")
        self._pending_session_save = pending["entries"] if pending else None
        self._pending_session_save_at = pending["at"] if pending else 0.0
        self._equipment_check = state.get("equipment_check") or None
        self._rename = state.get("rename") or None
        self._pending_true_velocity = state.get("pending_true_velocity") or None
        if state.get("atmosphere"):
            self.atmosphere = AtmosphereConditions(**state["atmosphere"])
        if state.get("wind"):
            self.wind = WindCondition(**state["wind"])

    def solver(self) -> tuple[TrajectorySolver, Rifle, Load]:
        rifle = self.store.get_active_rifle()
        load = rifle.get_active_load()
        solver = TrajectorySolver(
            muzzle_velocity_fps=load.muzzle_velocity_fps,
            bc=load.bc,
            drag_model=load.drag_model,
            scope_height_in=rifle.scope_height_in,
            atmosphere=self.atmosphere,
            wind=self.wind,
        )
        return solver, rifle, load

    def _expire_stale_sessions(self) -> None:
        """Clears any modal session that's been sitting untouched longer
        than _SESSION_STALE_SECONDS -- see that constant's comment for
        why this exists (a real, confirmed-live bug: an abandoned
        session silently absorbing a later, completely unrelated
        utterance instead of the shooter ever finding out it was still
        open)."""
        now = time.time()
        if self._setup is not None and now - self._setup.last_activity > _SESSION_STALE_SECONDS:
            self._setup = None
        if self._calibration is not None and now - self._calibration.last_activity > _SESSION_STALE_SECONDS:
            self._calibration = None
        if self._pending_delete is not None and now - self._pending_delete_at > _SESSION_STALE_SECONDS:
            self._pending_delete = None
        if self._pending_rifle_switch is not None and now - self._pending_rifle_switch_at > _SESSION_STALE_SECONDS:
            self._pending_rifle_switch = None
        if self._pending_load_switch is not None and now - self._pending_load_switch_at > _SESSION_STALE_SECONDS:
            self._pending_load_switch = None
        if self._pending_calibration_start and now - self._pending_calibration_start_at > _SESSION_STALE_SECONDS:
            self._pending_calibration_start = False
        if self._pending_setup_kind is not None and now - self._pending_setup_at > _SESSION_STALE_SECONDS:
            self._pending_setup_kind = None
            self._pending_setup_text = ""
        if self._pending_session_save is not None and now - self._pending_session_save_at > _SESSION_STALE_SECONDS:
            self._pending_session_save = None
        if self._rename is not None and now - self._rename.get("at", 0) > _SESSION_STALE_SECONDS:
            self._rename = None
        if (self._pending_true_velocity is not None
                and now - self._pending_true_velocity.get("at", 0) > _SESSION_STALE_SECONDS):
            self._pending_true_velocity = None
        if self._equipment_check is not None and now - self._equipment_check["at"] > _SESSION_STALE_SECONDS:
            self._equipment_check = None
        if self._session_log is not None and now - self._session_log.last_activity > _SESSION_LOG_STALE_SECONDS:
            self._session_log = None
        # Readings held awaiting a rifle/load answer follow the short
        # modal window, not the day-long log window -- an unanswered
        # question from minutes ago must not attach to a later, unrelated
        # switch.
        if (self._session_log is not None and self._session_log.unassigned
                and now - self._session_log.unassigned_at > _SESSION_STALE_SECONDS):
            self._session_log.unassigned = []

    def _requests_different_top_level_task(self, low: str) -> bool:
        """Whether `low` unambiguously asks for a different top-level task
        than whatever modal session is currently running -- only ever
        checked while a modal session is active (see handle()), so this
        never runs redundantly outside of one.

        Deliberately narrower than it could be, favoring a missed
        interrupt over a false one: a bare "100 yards" is a completely
        normal answer to "what yardage is it zeroed at?" mid-setup, NOT a
        solution request, so a distance alone never counts here -- only
        an explicit trigger word (solution/shoot) does. Same reasoning
        for "new rifle"/"new load": guarded against firing when we're
        already in that exact kind of setup, since "it's a new load I
        just made up, call it Test Load" is a real, plausible answer
        while naming a load, not a request to abandon the current draft
        and start another blank one."""
        already_rifle_setup = self._setup is not None and self._setup.kind == "rifle"
        already_load_setup = self._setup is not None and self._setup.kind == "load"

        if not already_rifle_setup and re.search(r"\b(?:new|add)\b.*\brifle\b", low):
            return True
        if not already_load_setup and re.search(r"\b(?:new|add|set ?up)\b.*\b(load|round)\b", low):
            return True
        if self._calibration is None and _looks_like_calibration_command(low):
            return True
        if re.search(r"\bswitch\b", low):
            return True
        # \bshoot\b alone missed "shooting" -- \b requires a boundary
        # right after "shoot", which "shooting" never has. Found live
        # (2026-09-06): stuck mid-calibration, "we're shooting distance
        # now" failed to interrupt for exactly this reason, alongside
        # "no, we're not doing velocities" and "I adjusted for wind, try
        # again" -- none of which contain any of this method's trigger
        # words at all, meaning today's fix only closes the "shoot" vs
        # "shooting" gap, not a full guarantee every plain-English way of
        # saying "get me out of this" will interrupt (that's the
        # limitation motivating the confirmation-gate fix alongside this
        # one -- see _start_calibration()).
        #
        # Excluding a "done/finished" signal here is a second, separate
        # fix (2026-09-07, found in a real range transcript): "shoot\w*"
        # widened to catch "shooting" ALSO matches "finish shooting" --
        # which doesn't mean "switch me to a solution," it means "I'm
        # done with calibration, wrap it up." Treating it as a top-level
        # switch cleared an active calibration session with 4 good shots
        # in it and never once asked to save -- the data was just gone,
        # a worse outcome than the original stuck-session bug this
        # trigger word exists to fix. A "done" signal here means let the
        # modal session's OWN wrap-up handling (a save prompt, not a
        # silent wipe) take this turn instead.
        if re.search(r"\b(solutions?|shoot\w*)\b", low) and not _DONE_SIGNAL_RE.search(low):
            return True
        return False

    def handle(self, text: str) -> str:
        t = _normalize_spoken_numbers(text.strip())
        if not t:
            return ""
        low = t.lower()
        self._last_reply_is_readout = False
        # Per-turn debug logging (2026-09-06, temporary for the current
        # build phase -- see api.py's log_conversation_turn call site):
        # api.py reads this right after handle() returns, same pattern as
        # _last_reply_is_readout above. Default assumes a fast, free
        # regex match; overwritten below for modal/pending turns, and by
        # _dispatch_intent() with the real tool name (or "converse") for
        # anything that reached the LLM.
        self._last_tool_name = "fast_path"

        self._expire_stale_sessions()

        # Equipment check: starting it drops whatever else was half-asked;
        # while it runs, every turn is an answer to it (it asks which rifle,
        # and "I'm shooting the Tikka" must not be heard as "shoot" -- the
        # top-level switch check below would), until it finishes or is
        # stopped.
        if _EQUIPMENT_CHECK_RE.search(low) and not re.search(r"\b(?:stop|cancel|end|abort)\b", low):
            self._last_tool_name = "equipment_check"
            self._clear_pending_for_new_task()
            return self._start_equipment_check()
        if self._equipment_check is not None:
            self._equipment_check["at"] = time.time()
            self._last_tool_name = "equipment_check_turn"
            return self._handle_equipment_check_turn(t)

        # Renaming rifles: "rename my rifles" walks through every rifle not
        # yet named by caliber and barrel length; "rename this rifle" does
        # the active one. While it runs, every turn is an answer to it,
        # unless it clearly asks for something else.
        if _RENAME_ALL_RE.search(low):
            self._last_tool_name = "rename_rifles"
            targets = self._rename_targets()
            if not targets and self.store.rifles:
                return "All your rifles are already named by caliber and barrel length."
            return self._start_rename(targets)
        rt = t
        for pattern, repl in _RENAME_REWRITES:
            rt = pattern.sub(repl, rt, count=1)
        m = _RENAME_ONE_RE.search(rt)
        if m:
            self._last_tool_name = "rename_rifle"
            try:
                active = self.store.get_active_rifle().name
            except ValueError:
                return "No rifle selected -- say 'switch rifle' first."
            return self._start_rename([active], custom=_spoken_name(m.group(1) or ""))
        m = _RENAME_NAMED_RE.search(rt)
        if m:
            reply = self._request_named_rename(m.group(1))
            if reply is not None:
                self._last_tool_name = "rename_rifle"
                return reply
        if self._rename is not None:
            if self._requests_different_top_level_task(low):
                self._rename = None
            else:
                self._last_tool_name = "rename_turn"
                return self._handle_rename_turn(t)

        # Top-level intent switching (2026-09-05, deployed to main
        # 2026-09-06 after being confirmed live-broken again in
        # production -- this fix existed on an in-progress branch but
        # never actually shipped): confirmed live, repeatedly, that once
        # a modal session (setup/calibration) started, EVERY utterance
        # got swallowed by it -- only a tiny fixed set of exact cancel
        # phrases ("cancel", "never mind", "quit"...) could ever escape
        # it. A clearly-stated request for a different top-level task
        # ("add a new rifle" while mid-load-setup, "give me a solution"
        # while mid-calibration) got treated as a field answer or a shot
        # reading instead of what it actually was -- Rick's own read on
        # this: it's a state-machine gap, not a vocabulary gap, and the
        # fix is checking for a mode switch FIRST, before committing the
        # utterance to whatever's currently running. Clearing state here
        # and falling through to the normal (non-modal) handling below
        # reuses every existing dispatch path (start_rifle_setup,
        # start_load_setup, switch_rifle, drop-at-range, calibration)
        # exactly as-is -- nothing about how those commands themselves
        # work changes, only when they're allowed to fire.
        # Real range-test log, 2026-09-27: this escape hatch only covered
        # _setup/_calibration -- the shorter single-turn confirmation gates
        # below (rifle switch, load switch, delete, calibration-start,
        # setup-start, session-save) never got it. Confirmed live: stuck on
        # a rifle-switch confirm that had drifted to the wrong candidate
        # list, "switch to the AR-15 20-inch Faxon" was said five different
        # ways over three minutes and every one was forced against that
        # stale, unrelated list instead of being heard as a fresh command --
        # the exact same state-machine gap the 2026-09-05 fix above closed
        # for setup/calibration, just left open here. Same fix, same reason.
        any_pending_confirm = (
            self._pending_delete is not None or self._pending_rifle_switch is not None
            or self._pending_load_switch is not None or self._pending_calibration_start
            or self._pending_setup_kind is not None or self._pending_session_save is not None
            or self._pending_true_velocity is not None
        )
        if (self._setup is not None or self._calibration is not None or any_pending_confirm) \
                and self._requests_different_top_level_task(low):
            self._clear_pending_for_new_task()
        # A guided load/rifle setup interview is modal: once it's running,
        # every utterance is directed at it (a field value, a correction,
        # or a way out) until it's confirmed or cancelled -- including
        # "quit"/"exit", which cancel the interview here rather than the
        # whole session.
        elif self._setup is not None:
            self._setup.last_activity = time.time()
            self._last_tool_name = "setup_turn"
            return self._handle_setup_turn(t)

        # Same modal pattern as setup, above: while a calibration is
        # running, every utterance is a shot reading, a control phrase
        # ("average", "discard that", "end calibration"), or a way out.
        elif self._calibration is not None:
            self._calibration.last_activity = time.time()
            self._last_tool_name = "calibration_turn"
            return self._handle_calibration_turn(t)

        # A destructive action -- one confirmation gate, no separate
        # session class needed for a single yes/no.
        if self._pending_delete is not None:
            self._pending_delete_at = time.time()
            self._last_tool_name = "delete_confirm"
            return self._handle_delete_confirm(t)

        if self._pending_rifle_switch is not None:
            self._pending_rifle_switch_at = time.time()
            self._last_tool_name = "switch_rifle_confirm"
            return self._handle_rifle_switch_confirm(t)

        if self._pending_load_switch is not None:
            self._pending_load_switch_at = time.time()
            self._last_tool_name = "switch_load_confirm"
            return self._handle_load_switch_confirm(t)

        if self._pending_calibration_start:
            self._pending_calibration_start_at = time.time()
            self._last_tool_name = "calibration_start_confirm"
            return self._handle_calibration_start_confirm(t)

        if self._pending_setup_kind is not None:
            self._pending_setup_at = time.time()
            self._last_tool_name = "setup_start_confirm"
            return self._handle_setup_start_confirm(t)

        if self._pending_session_save is not None:
            self._pending_session_save_at = time.time()
            self._last_tool_name = "session_save_confirm"
            return self._handle_session_save_confirm(t)

        if self._pending_true_velocity is not None:
            self._last_tool_name = "true_velocity_confirm"
            return self._handle_true_velocity_confirm(t)

        # Where the hits landed -> the speed that explains them.
        if _HITS_WORD_RE.search(low) and not re.search(r"\bwind", low):
            rng, elev = _HITS_RANGE_RE.search(low), _HITS_ELEV_RE.search(low)
            if rng and elev:
                self._last_tool_name = "true_velocity"
                return self._request_true_velocity(float(rng.group(1)), float(elev.group(1)), elev.group(2))

        if low in ("help", "?"):
            return HELP_TEXT
        if low in ("quit", "exit"):
            raise SystemExit(0)
        # Fast, free path for the small talk that's common enough not to
        # burn an LLM call on -- everything else genuinely conversational
        # ("rough day at the range", "you're the best", an open question
        # about reloading) falls through to extract_intent()'s own
        # "converse" result (2026-09-05) rather than a separate personality
        # call -- it's allowed to just talk, not only classify a command.
        if low in ("hi", "hello", "hey"):
            # No name: this used to include "Hey, Rick." from the single-user
            # days, which every other account heard a third of the time.
            return random.choice(["Hey.", "Hey there.", "What's up?"])
        if re.search(r"\b(thanks|thank you|good job|nice work|well done)\b", low):
            return random.choice(["Anytime.", "You got it.", "That's what I'm here for."])
        if low == "status":
            return self._status()
        # Wind-only status (2026-09-18, real feedback: reading back the
        # whole rifle/load/conditions block is right ONCE at the start of
        # a session, but exactly the wrong amount of information when
        # what's actually being confirmed mid-string is just the wind).
        # Checked before "list rifles"/"list loads" below since none of
        # those literal-match phrases overlap with this one.
        if re.search(r"\bwind\s*check\b|\bcheck\s*(?:the\s*)?wind\b|"
                     r"\bwhat.?s\s*(?:my|the)\s*wind\b|\bcurrent\s*wind\b|\bwind\s*status\b", low):
            return self._wind_status()
        # Session log commands (component 2). Explicit and deterministic,
        # so they work in ordinary wake-word mode too -- readings logged
        # in Session Mode stay saveable afterward.
        # No digit allowed: "save the velocity as 1150" is a field
        # correction (update_load_field's job), not a request to save the
        # logged session readings.
        if re.search(r"\bsave\b.*\b(velocit\w*|readings|chrono(?:graph)?(?: data)?)\b", low) and not re.search(
            r"\d", low
        ):
            return self._request_save_session_velocities()
        if re.search(r"\bsession\s+(summary|recap|log)\b|\bhow many (?:shots|readings)\b", low):
            return self._session_summary()
        # Read aloud, so never more than a few names (Rick, 2026-11-16).
        if low == "list rifles":
            rifles = list(self.store.rifles.values())
            if len(rifles) <= MAX_SPOKEN_LIST:
                return "\n".join(r.name for r in rifles) or "No rifles configured."
            calibers = list(dict.fromkeys(r.caliber.strip() for r in rifles if r.caliber.strip()))
            in_cals = short_list(calibers, "and")
            if in_cals:
                return f"You have {len(rifles)} rifles, in {in_cals}."
            return f"You have {len(rifles)} rifles" + (f", in {len(calibers)} calibers." if calibers else ".")
        if low == "list loads":
            rifle = self.store.get_active_rifle()
            loads = list(rifle.loads.values())
            if len(loads) <= MAX_SPOKEN_LIST:
                return "\n".join(ld.name for ld in loads) or "No loads configured."
            weights = short_list([f"{w:g}" for w in dict.fromkeys(ld.bullet_weight_gr for ld in loads)], "and")
            return (f"You have {len(loads)} loads on the {rifle.name}"
                    + (f", in {weights} grain." if weights else "."))

        m = re.search(r"\benergy at (?:the )?(muzzle|[\d.]+)\s*(?:yd|yard|yards)?\b", low)
        if m:
            return self._energy_at(0.0 if m.group(1) == "muzzle" else float(m.group(1)))

        m = re.search(r"drop at ([\d.]+)\s*(?:yd|yard|yards)", low)
        if m:
            return self._drop_at_applying_embedded_wind(float(m.group(1)), low)

        m = re.search(r"^table(?:\s+to\s+([\d.]+)\s*(?:yd|yard|yards))?"
                       r"(?:\s+every\s+([\d.]+)\s*(?:yd|yard|yards))?", low)
        if low.startswith("table"):
            max_range = float(m.group(1)) if m and m.group(1) else 500.0
            step = float(m.group(2)) if m and m.group(2) else 100.0
            return self._table(max_range, step)

        # "repeat windage/elevation/solution" -- re-speaks the last drop-at
        # solution from memory rather than recalculating, so it works even
        # right after a load/condition switch that hasn't been re-queried
        # yet. Checked with word boundaries so it doesn't fire on unrelated
        # phrases that happen to contain "again".
        # In Session Mode, an utterance carrying a velocity-sized number
        # ("chrono says 1150", "and again, 1162") is narration for the
        # session tracker, not a command -- without this, the
        # calibration-word and repeat/again fast paths below would grab
        # it first (starting a modal calibration session, or re-reading
        # the last solution) before the tracker ever saw it. Deliberately
        # only when a 3-5 digit number is present: bare command phrases
        # ("start calibration", "repeat elevation") carry none and keep
        # working exactly as before.
        session_reading = bool(self._session_mode and re.search(r"\b\d{3,5}(?:\.\d+)?\b", low))
        if not session_reading and re.search(r"\b(repeat|again)\b", low):
            if re.search(r"\bwindage\b", low):
                return self._repeat("windage")
            if re.search(r"\belevation\b", low):
                return self._repeat("elevation")
            return self._repeat("solution")

        # "Can you switch to a new rifle?" (real range test, 2026-09-23):
        # "switch" plus "new rifle" used to fall into the setup regexes just
        # below and start a brand-new-rifle interview, when the shooter meant
        # another rifle they already have. The two readings are opposites
        # (one adds data, one doesn't), so ask instead of guessing -- and
        # reuse the switch disambiguation gate so the very next answer
        # ("the AR-15") resolves against the real list.
        m = re.search(r"\bswitch\b.*\b(?:a |another )?new (rifle|load)\b", low)
        if m:
            if m.group(1) == "rifle":
                names = list(self.store.rifles.keys())
                if not names:
                    return "No rifles saved yet -- say 'new rifle' to set one up."
                self._pending_rifle_switch = names
                self._pending_rifle_switch_at = time.time()
                # Asked by caliber, never by reading every rifle (Rick, 2026-11-16).
                if len(names) == 1:
                    question = confirm_question(self.store.rifles[names[0]])
                else:
                    question = "What caliber?"
                return (f"Which rifle do you want to switch to? {question} "
                        f"Or say 'set up a new rifle' to add one.")
            try:
                rifle = self.store.get_active_rifle()
                names = list(rifle.loads.keys())
            except ValueError:
                names = []
            if not names:
                return "No loads saved on this rifle yet -- say 'new load' to set one up."
            self._pending_load_switch = names
            self._pending_load_switch_at = time.time()
            listed = short_list(names)
            question = f" -- {listed}?" if listed else f"? {which_load_question(list(rifle.loads.values()), rifle.name)}"
            return (f"Which load do you want to switch to{question} "
                    f"Or say 'set up a new load' to add one.")

        # Start a guided voice interview for a brand new load/rifle --
        # deliberately distinct from "switch to <name>" above, which only
        # ever selects among loads/rifles that already exist. "Load setup" /
        # "rifle setup" (noun order, said aloud by Rick 2026-09-23) used to
        # miss this and go through the slower, confirm-gated LLM path.
        if re.search(r"\b(?:new|add|set ?up|create)\b.*\bload\b|\bload\s+set ?up\b", low):
            return self._start_setup("load", t)
        if re.search(r"\b(?:new|add|set ?up|create)\b.*\brifle\b|\brifle\s+set ?up\b", low):
            return self._start_setup("rifle", t)

        if not session_reading and _looks_like_calibration_command(low):
            return self._start_calibration()

        m = re.search(r"\b(?:delete|remove|get rid of)\b\s*(?:the\s+)?(.*)", low)
        if m:
            # No longer requires the literal word "rifle" -- Rick's own
            # report (2026-09-06): "get rid of the 5.7x28 11 inch" has
            # no noun at all (some of what's stored here are pistols,
            # not rifles), just a caliber/barrel-length description.
            # Whatever's left after the delete verb becomes a fuzzy
            # query, same net find_rifle() already casts for switching.
            return self._request_delete_rifle_by_query(m.group(1).strip())

        m = re.search(r"switch rifle to (.+)", low)
        if m:
            return self._switch_rifle(m.group(1).strip())

        # "Now just switch rifles, the AR-15 Faxon 20 inch" (real range
        # test, 2026-09-23): the target follows "rifles" with no "to", so the
        # exact-phrase pattern above missed it, it fell through to the LLM,
        # which answered from stale conversational memory instead of
        # switching. Any phrasing of "switch (to the) rifle(s) [to] <name>"
        # is unambiguous; with no name after it, it still falls through so
        # the LLM can ask which one.
        m = re.search(
            r"\bswitch(?:\s+(?:me|us|over))*\s+(?:to\s+)?(?:the\s+)?rifles?\b[\s,]*"
            r"(?:to\s+|over to\s+)?(?:the\s+|my\s+)?(.+)", low)
        if m and m.group(1).strip():
            return self._switch_rifle(m.group(1).strip())

        m = re.search(r"switch to (.+)", low)
        if m:
            return self._switch_load(m.group(1).strip())

        m = re.search(r"what zero minimizes my spread out to ([\d.]+)\s*(?:yd|yard|yards)", low)
        if m:
            return self._minimum_spread_zero(float(m.group(1)))

        m = re.search(
            r"seeing (-?[\d.]+)\s*clicks?(?:\s*(?:difference|diff))?\s*at\s*([\d.]+)\s*(?:yd|yard|yards)"
            r"(?:,?\s*from\s*([\d.]+)\s*(?:yd|yard|yards))?", low)
        if m:
            observed = float(m.group(1))
            los = float(m.group(2))
            ref = float(m.group(3)) if m.group(3) else 100.0
            return self._solve_angle(observed, los, ref)

        m = re.search(
            r"set conditions temp (-?[\d.]+)\s*pressure ([\d.]+)\s*altitude (-?[\d.]+)\s*humidity ([\d.]+)",
            low)
        if m:
            return self._apply_conditions_update(
                temp_f=float(m.group(1)), pressure_inhg=float(m.group(2)),
                altitude_ft=float(m.group(3)), humidity_pct=float(m.group(4)),
            )

        m = re.search(r"set wind ([\d.]+)\s*mph from ([\d.]+)\s*o.?clock", low)
        if m:
            return self._set_wind(float(m.group(1)), float(m.group(2)))

        # Fallback for natural phrasing that doesn't match "drop at X
        # yards" literally -- "set range for 400 yard and give solution",
        # "range 400 yards", "give me a solution for 400 yards" all land
        # here. A range number is by far the most common thing anyone
        # actually says, spoken or typed, so once nothing more specific
        # matched, any bare "<number> yd/yard/yards/yrd" is treated as a
        # drop-at-range request rather than forcing one exact phrasing.
        # Excludes "zero" (2026-09-07, confirmed live): "change the zero
        # distance to 15 yards" and every phrasing like it is a
        # correction to the load's saved zero_distance_yd -- update_load_
        # field's job -- not a solution request, but this fast-path fired
        # on the "15 yards" it also contains before update_load_field's
        # LLM tool ever got a chance to run. No genuine solution request
        # naturally uses the word "zero" ("give me a solution at 400
        # yards" never does), so excluding it here is safe.
        if "zero" not in low:
            m = re.search(r"(\d+\.?\d*)\s*(?:yd|yrd|yard|yards)\b", low)
            if m:
                return self._drop_at_applying_embedded_wind(float(m.group(1)), low)

        # Last resort: every fast, free, exact pattern above missed.
        # Rather than keep discovering and patching one rigid regex at a
        # time as new phrasings turn up, hand this off to an LLM that
        # only decides *which* command was meant and *what* the
        # parameters are -- the actual math still runs through the same
        # deterministic functions every other path above uses.
        # session_context is only passed in Session Mode, and only as a
        # kwarg when set -- outside it this is the exact same call as
        # before Session Mode existed.
        intent_kwargs = {}
        if self._session_mode:
            intent_kwargs["session_context"] = self._session_context()
        result = extract_intent(t, history=self._chat_history, **intent_kwargs)
        if result is None:
            return "Didn't understand that. Type 'help' for supported commands."
        return self._dispatch_intent(*result, original_text=t)

    def _dispatch_intent(self, name: str, args: dict, original_text: str) -> str:
        # Overwrites handle()'s "fast_path" default with the real
        # LLM-classified name (including "converse") -- see handle()'s
        # own comment on _last_tool_name.
        self._last_tool_name = name
        # Two different failure modes need two different responses: the
        # LLM giving back malformed/missing arguments (its fault, a
        # generic "didn't understand" is honest) versus a well-formed,
        # correctly-understood request that just doesn't match anything
        # (e.g. a genuinely unknown load name) -- that one should surface
        # its real message, same as every deterministic regex path above
        # already does by not catching KeyError/ValueError at all.
        try:
            if name in ("get_drop_at_range", "get_energy_at_range"):
                range_yd = float(args["range_yd"])
            elif name == "switch_load":
                load_query = str(args["query"])
            elif name == "switch_rifle":
                rifle_query = str(args["query"])
                # Load info volunteered in the same breath as the switch
                # (see switch_rifle's own tool description in intent.py)
                # -- stripped of its "new_load_" prefix so the keys match
                # Load's own field names directly.
                new_load_fields = {
                    k[len("new_load_"):]: v for k, v in args.items()
                    if k.startswith("new_load_") and _is_real_value(v)
                }
            elif name == "get_minimum_spread_zero":
                max_range_yd = float(args["max_range_yd"])
            elif name == "solve_incline_angle":
                observed = float(args["observed_diff_clicks"])
                los = float(args["line_of_sight_distance_yd"])
                ref = float(args.get("reference_distance_yd") or 100.0)
            elif name == "set_wind":
                speed = float(args["speed_mph"])
                clock_hours = float(args["clock_hours"])
            elif name == "repeat_last_solution":
                part = str(args.get("part") or "solution")
            elif name == "delete_rifle":
                delete_query = str(args.get("query") or "")
            elif name == "rename_rifle":
                rename_args = (str(args.get("rifle") or ""), str(args.get("new_name") or ""),
                               bool(args.get("wants_suggestion")))
            elif name not in ("set_conditions", "get_status", "converse", "update_rifle_field",
                               "update_load_field", "start_load_setup", "start_rifle_setup",
                               "start_calibration", "log_session_observation"):
                return "Didn't understand that. Type 'help' for supported commands."
        except (KeyError, ValueError, TypeError):
            return "Didn't understand that. Type 'help' for supported commands."

        if name == "get_drop_at_range":
            return self._drop_at(range_yd)
        if name == "get_energy_at_range":
            return self._energy_at(range_yd)
        if name == "switch_load":
            return self._switch_load(load_query)
        if name == "switch_rifle":
            return self._switch_rifle(rifle_query, new_load_fields)
        if name == "get_minimum_spread_zero":
            return self._minimum_spread_zero(max_range_yd)
        if name == "solve_incline_angle":
            return self._solve_angle(observed, los, ref)
        if name == "set_conditions":
            return self._apply_conditions_update(
                temp_f=args.get("temp_f"), pressure_inhg=args.get("pressure_inhg"),
                altitude_ft=args.get("altitude_ft"), humidity_pct=args.get("humidity_pct"),
            )
        if name == "set_wind":
            return self._set_wind(speed, clock_hours)
        if name == "repeat_last_solution":
            return self._repeat(part if part in ("elevation", "windage") else "solution")
        if name == "start_load_setup":
            return self._request_start_setup("load", original_text)
        if name == "start_rifle_setup":
            return self._request_start_setup("rifle", original_text)
        if name == "start_calibration":
            return self._request_start_calibration()
        if name == "update_rifle_field":
            return self._update_rifle_fields(args)
        if name == "update_load_field":
            return self._update_load_fields(args)
        if name == "delete_rifle":
            return self._request_delete_rifle_by_query(delete_query)
        if name == "rename_rifle":
            return self._rename_from_parts(*rename_args)
        if name == "log_session_observation":
            # Only meaningful in Session Mode (the tool is only offered
            # then) -- ignored otherwise rather than logging into a
            # session the shooter never started.
            if not self._session_mode:
                return "Didn't understand that. Type 'help' for supported commands."
            return self._apply_session_observation(args, original_text)
        if name == "converse":
            reply = _ascii_speech(str(args.get("reply") or "")).strip()
            if not reply:
                return "Didn't understand that. Type 'help' for supported commands."
            self._remember_chat_turn(original_text, reply)
            return reply
        return self._status()  # only get_status left

    def _forget_chat_history(self) -> None:
        """Clears the open-ended conversation memory. Called whenever the
        active rifle/load or a saved value changes: that memory can hold a
        reply that STATED the old state ("you've got the AR-15 active"), and
        the model was confirmed to repeat it 22 minutes and several changes
        later (real range test, 2026-09-23: "You're already on the AR-15"
        while actually on a different rifle). Cheaper and safer than
        trying to detect which remembered sentences went stale."""
        self._chat_history = []

    def _remember_chat_turn(self, user_text: str, reply: str) -> None:
        """Appends one exchange to the rolling conversational-memory
        buffer, trimmed to the last _CHAT_HISTORY_MAX_TURNS exchanges so
        the context sent to the LLM on every subsequent turn stays
        bounded rather than growing for the whole session."""
        self._chat_history.append({"role": "user", "content": user_text})
        self._chat_history.append({"role": "assistant", "content": reply})
        max_messages = _CHAT_HISTORY_MAX_TURNS * 2
        if len(self._chat_history) > max_messages:
            self._chat_history = self._chat_history[-max_messages:]

    # Setup-tone helpers: switching load/rifle/wind happens at the bench,
    # between strings -- not mid-shot -- so these read as a conversational
    # confirmation rather than the clipped numeric callouts _drop_at() and
    # _solve_angle() use for in-the-moment, live-fire solutions.

    def _switch_load(self, query: str) -> str:
        # Range retest, 2026-09-06: a flat "No load matching X" (the bare
        # KeyError text from find_load(), previously left to propagate
        # untouched) read as a flatly wrong, argumentative denial when
        # Rick asked for a load that genuinely existed -- he'd push back,
        # get an apology and a correct list of what's saved, then get the
        # SAME flat denial again on the identical next request. That
        # back-and-forth wasn't a personality/tone problem (this message
        # was never LLM-generated at all, just a terse Python string);
        # it's a UX gap -- the caller had to argue to get the same
        # information this could have offered immediately. Catching the
        # failure here and listing what's actually saved (ambiguous
        # candidates if there's a specific tie, every load on the rifle
        # if nothing matched at all) gives that helpful answer on the
        # first try instead of requiring a correction first.
        # Loads are shared by caliber: whatever the other rifles of this
        # caliber have is available here too (2026-11-16).
        try:
            self._share_into(self.store.get_active_rifle())
        except ValueError:
            pass
        try:
            load = self.store.set_active_load(query)
        except KeyError:
            rifle = self.store.get_active_rifle()
            candidates = rifle.find_load_matches(query) or []
            # Real range-test log, 2026-09-27: "switch to X" defaults to a LOAD
            # switch (below), but Rick named a RIFLE ("switch to the AR-15
            # 20-inch Faxon") without saying the word "rifle" -- with no load
            # matching that name, this used to fall straight into asking him to
            # pick from the current rifle's own loads, none of which were what
            # he'd named, and every later attempt hit the same wall. If nothing
            # on the current rifle matches but the name matches a saved RIFLE
            # instead, that's what was actually meant -- switch to it.
            if not candidates:
                rifle_candidates = self.store.find_rifle_matches(query) or []
                if len(rifle_candidates) == 1:
                    return self._switch_rifle(rifle_candidates[0].name)
            options = candidates if candidates else list(rifle.loads.values())
            if not options:
                return f"No loads saved yet on the {rifle.name}."
            names = [o.name for o in options]
            # See _ORDINAL_CHOICE_WORDS above: remember that this question
            # was asked so the very next answer resolves against it,
            # instead of getting freshly (and wrongly) classified.
            self._pending_load_switch = names
            self._pending_load_switch_at = time.time()
            if len(names) > MAX_SPOKEN_LIST:
                return (f"I'm not finding exactly one load matching '{query}' on the {rifle.name}. "
                        f"{which_load_question(options, rifle.name)}")
            listed = ", ".join(names)
            return (f"I'm not finding exactly one load matching '{query}' on the "
                    f"{rifle.name} -- here's what's saved: {listed}. Which one do you want?")
        self.store.save()
        self._forget_chat_history()
        reply = f"Alright, you're on the {load.name} now -- {load.muzzle_velocity_fps:.0f} feet per second."
        return f"{reply} {spoken_estimate_note(load)}".strip()

    def _resolve_pending_choice(self, candidates: list[str], text: str) -> str | None:
        """Resolves a follow-up answer to a 'which one do you mean?' prompt
        against the EXACT candidate list that prompt just offered -- an
        ordinal ("the second one"), a name repeated back whole or in
        part, or just the one distinctive word that actually tells the
        candidates apart ("the Wylde one"). Deliberately scoped to only
        the offered candidates, never the full rifle/load set, so this
        can only ever pick something that was actually on the table,
        never silently jump to something else entirely. Returns None
        (not a guess) when it can't resolve confidently -- either no
        candidate shares any real word with the answer, or more than one
        ties for the best match -- so the caller re-asks instead of
        picking wrong.

        Word-overlap, not the stricter all-tokens-must-match rule
        find_rifle_matches()/find_load_matches() use for full-catalog
        search: this only ever chooses among a small, already-known
        candidate list, so favoring the candidate sharing the most real
        words with the answer is safe here in a way it wouldn't be
        searching the whole saved set."""
        low = text.lower().strip()
        for word, idx in _ORDINAL_CHOICE_WORDS.items():
            if idx < len(candidates) and re.search(rf"\b{word}\b", low):
                return candidates[idx]
        exact = [c for c in candidates if c.strip().lower() == low]
        if len(exact) == 1:
            return exact[0]
        contained = [c for c in candidates if c.lower() in low or low in c.lower()]
        if len(contained) == 1:
            return contained[0]
        answer_words = {w for w in re.findall(r"[a-z0-9]+", low) if w not in _DISAMBIGUATION_FILLER_WORDS}
        if answer_words:
            scored = []
            for c in candidates:
                shared = answer_words & set(re.findall(r"[a-z0-9]+", c.lower()))
                # Real range-test log, 2026-09-27: "Neither ... the AR-15 20-inch
                # Faxon" got matched to a candidate named "... 11 inch" on the
                # strength of the one word "inch" alone -- a measurement unit or
                # a bare number is nearly guaranteed to show up by coincidence in
                # any sentence with a caliber or barrel length in it, so it's not
                # real evidence of which candidate was meant. A match needs at
                # least one shared word that isn't just a unit/number.
                if shared - _WEAK_EVIDENCE_WORDS - {w for w in shared if w.isdigit()}:
                    scored.append((len(shared), c))
            if len(scored) == 1:
                return scored[0][1]
            if len(scored) > 1:
                scored.sort(key=lambda pair: pair[0], reverse=True)
                if scored[0][0] > scored[1][0]:
                    return scored[0][1]
        return None

    def _handle_rifle_switch_confirm(self, text: str) -> str:
        candidates = self._pending_rifle_switch or []
        if _CANCEL_WORD_RE.match(text.lower().strip()):
            self._pending_rifle_switch = None
            return "Okay, never mind."
        chosen, reask = self._narrow_rifle_switch(candidates, text)
        if chosen is None:
            return reask
        self._pending_rifle_switch = None
        reply = self._switch_rifle(chosen)
        # Readings held while this was ambiguous (Session Mode) attach now
        # -- only if the switch really resolved rather than re-asking.
        if self._pending_rifle_switch is None:
            reply += self._resolve_held_readings_after_rifle_switch()
        return reply

    def _rifle_question(self, names: list[str], asked_caliber: bool = True) -> str:
        """What to ask about rifles still in the running: a confirm for one,
        else the caliber, else the barrel length, else (a few) their names."""
        rifles = [self.store.rifles[n] for n in names if n in self.store.rifles]
        if len(rifles) == 1:
            return confirm_question(rifles[0])
        return next_rifle_question(rifles, asked_caliber=asked_caliber)[0]

    def _narrow_rifle_switch(self, candidates: list[str], text: str) -> tuple[str | None, str]:
        """An answer to "which rifle?": (the rifle, "") once it's pinned down,
        else (None, the next question). Narrows by caliber and barrel length
        as well as by name, and never reads more than a few names back."""
        rifles = [self.store.rifles[n] for n in candidates if n in self.store.rifles]
        low = text.lower().strip()
        if len(rifles) == 1 and (_CONFIRM_YES_WORD_RE.match(low) or _RIGHT_YES_RE.match(low)):
            return rifles[0].name, ""
        no = _CONFIRM_NO_RE.match(low)
        if len(rifles) == 1 and no and not no.group(3).strip():
            self._pending_rifle_switch = None
            return None, "Okay, never mind."
        few = len(rifles) <= MAX_SPOKEN_LIST
        expect_barrel = len(rifles) > 1 and next_rifle_question(rifles, asked_caliber=True)[1] == "barrel"
        narrowed, heard = narrow_rifles(rifles, text, expect_barrel=expect_barrel)
        if heard and len(narrowed) == 1:
            return narrowed[0].name, ""
        if heard and 1 < len(narrowed) < len(rifles):
            self._pending_rifle_switch = [r.name for r in narrowed]
            return None, self._rifle_question(self._pending_rifle_switch)
        chosen = (None if not few and _has_ordinal(text)
                  else self._resolve_pending_choice(candidates, text))
        if chosen is not None:
            return chosen, ""
        if heard and not narrowed:
            return None, f"None of them fits that. {self._rifle_question(candidates)}"
        listed = short_list(candidates, "or")
        if listed and len(candidates) > 1:
            return None, f"Didn't catch which one -- {listed}. Which one do you mean?"
        return None, f"Didn't catch which one. {self._rifle_question(candidates)}"

    def _resolve_held_readings_after_rifle_switch(self) -> str:
        """Readings held during a rifle disambiguation only ever attach to
        a load the shooter has actually pinned down: automatically when the
        rifle has exactly one load, otherwise by asking which load first
        (reusing the load-disambiguation gate). Landing them on whatever
        load that rifle happened to have active would be a guess -- and a
        wrong guess is silent data corruption."""
        log = self._session_log
        if log is None or not log.unassigned:
            return ""
        try:
            rifle = self.store.get_active_rifle()
        except ValueError:
            return ""
        if len(rifle.loads) > 1:
            names = list(rifle.loads.keys())
            self._pending_load_switch = names
            self._pending_load_switch_at = time.time()
            listed = short_list(names)
            if listed:
                return f" Which load are the {len(log.unassigned)} held readings on -- {listed}?"
            return (f" Which load are the {len(log.unassigned)} held readings on? "
                    f"{which_load_question(list(rifle.loads.values()), rifle.name)}")
        return self._flush_unassigned_velocities()

    def _handle_load_switch_confirm(self, text: str) -> str:
        candidates = self._pending_load_switch or []
        if _CANCEL_WORD_RE.match(text.lower().strip()):
            self._pending_load_switch = None
            return "Okay, never mind."
        listed = short_list(candidates)
        chosen = (None if not listed and _has_ordinal(text)
                  else self._resolve_pending_choice(candidates, text))
        if chosen is None:
            # A bullet weight ("the 140s") narrows the loads still in the running.
            try:
                rifle = self.store.get_active_rifle()
                loads = [rifle.loads[n] for n in candidates if n in rifle.loads]
            except ValueError:
                rifle, loads = None, []
            fits, heard = narrow_loads(loads, text)
            if heard and len(fits) == 1:
                chosen = fits[0].name
            elif heard and 1 < len(fits) < len(loads):
                self._pending_load_switch = [ld.name for ld in fits]
                return which_load_question(fits, rifle.name)
        if chosen is None:
            if listed:
                return f"Didn't catch which one -- {listed}. Which one do you want?"
            return f"Didn't catch which one. {which_load_question(loads, rifle.name if rifle else 'rifle')}"
        self._pending_load_switch = None
        reply = self._switch_load(chosen)
        if self._pending_load_switch is None:
            reply += self._flush_unassigned_velocities()
        return reply

    def _velocity_for_elevation(self, rifle: Rifle, load: Load, range_yd: float, elev_mrad: float) -> float | None:
        """The muzzle velocity at which the solver's elevation at range_yd
        equals what actually hit. Elevation falls as speed rises, so a
        bisection between 800 and 5000 fps finds it; None if no speed in
        that span gives it."""
        def elevation(fps: float) -> float:
            solver = TrajectorySolver(
                muzzle_velocity_fps=fps, bc=load.bc, drag_model=load.drag_model,
                scope_height_in=rifle.scope_height_in, atmosphere=self.atmosphere, wind=self.wind,
            )
            try:
                point = solver.at_range(load.zero_distance_yd, range_yd)
            except ValueError:
                return float("inf")   # too slow to get there at all
            return report_for_point(point, rifle.click_value_mrad).drop_mrad
        lo, hi = 800.0, 5000.0
        e_lo, e_hi = elevation(lo), elevation(hi)
        if not (e_hi <= elev_mrad <= e_lo):
            return None
        for _ in range(40):
            mid = (lo + hi) / 2
            if elevation(mid) > elev_mrad:
                lo = mid
            else:
                hi = mid
            if hi - lo < 0.5:
                break
        return round((lo + hi) / 2)

    def _request_true_velocity(self, range_yd: float, amount: float, unit: str) -> str:
        try:
            _, rifle, load = self.solver()
        except ValueError as exc:
            return str(exc)
        unit = unit.lower().replace(".", "").replace(" ", "")
        if unit.startswith("click"):
            elev_mrad, said = amount * rifle.click_value_mrad, f"{amount:g} clicks"
        elif unit == "moa":
            elev_mrad, said = moa_to_mrad(amount), f"{amount:g} M O A"
        else:
            elev_mrad, said = amount, f"{amount:g} mils"
        if range_yd <= load.zero_distance_yd + 50:
            return (f"{range_yd:.0f} yards is too close to the {load.zero_distance_yd:g}-yard zero to tell the "
                    f"speed from. Tell me a hit at a longer range.")
        fps = self._velocity_for_elevation(rifle, load, range_yd, elev_mrad)
        if fps is None:
            return f"{said} at {range_yd:.0f} yards doesn't fit any sensible speed for the {load.name}. Check the numbers?"
        old = load.muzzle_velocity_fps
        kind = "estimate" if is_estimate(load) else "saved speed"
        self._pending_true_velocity = {"rifle": rifle.name, "load": load.name, "fps": fps, "said": said,
                                       "range_yd": range_yd, "at": time.time()}
        return (f"{said} at {range_yd:.0f} yards works out to {fps:.0f} feet per second for the {load.name} "
                f"in the {rifle.name}, against the {old:.0f} {kind}. Save it?")

    def _handle_true_velocity_confirm(self, text: str) -> str:
        low = text.lower().strip()
        pending = self._pending_true_velocity
        self._pending_true_velocity = None
        if not (_CONFIRM_YES_WORD_RE.match(low) or (
            re.search(r"\b(correct|right)\b", low) and not _NEGATED_CONFIRM_RE.search(low)
        )):
            return "Okay, speed unchanged."
        try:
            load = self.store.update_load_velocity(pending["rifle"], pending["load"], pending["fps"])
        except (KeyError, ValueError):
            return f"Couldn't find the {pending['load']} anymore, so nothing was saved."
        note = f"Trued from hits: {pending['said']} at {pending['range_yd']:.0f} yards."
        load.notes = f"{load.notes} {note}".strip() if load.notes else note
        self.store.save()
        self._forget_chat_history()
        return f"Saved -- the {load.name} is now {pending['fps']:.0f} feet per second in the {pending['rifle']}."

    def _share_into(self, rifle: Rifle) -> list[str]:
        """Gives a rifle its caliber's loads it doesn't have yet, saved."""
        added = share_into(self.store, rifle)
        if added:
            self.store.save()
        return added

    def _shared_loads_note(self, rifle: Rifle, added: list[str]) -> str:
        if not added:
            return ""
        what = short_list(added, "and") or f"{len(added)} loads"
        return (f" It now has {what} from your other {family_label(rifle)} rifles, "
                f"with speeds estimated for its barrel length.")

    def _switch_rifle(self, query: str, new_load_fields: dict | None = None) -> str:
        # Live demo bug (2026-09-06): this used to let find_rifle()'s bare
        # KeyError propagate straight through to speech -- confirmed live,
        # a genuinely ambiguous query ("300 blackout" matching two saved
        # rifles) came back as the raw Python repr of the candidate list
        # ("'300 blackout' matches multiple rifles: ['300 Blackout 16in
        # Generic', '300 Blackout 7in Aero Precision']"), not a sentence.
        # Same fix _switch_load() already got for the identical bug shape
        # -- list what's actually saved and ask, instead of leaking an
        # exception's string representation as if it were dialogue.
        try:
            rifle = self.store.set_active_rifle(query)
        except KeyError:
            candidates = self.store.find_rifle_matches(query) or []
            if not candidates:
                return f"I couldn't find anything matching '{query}'. You may need to check the name in Settings."
            names = [r.name for r in candidates]
            # See _ORDINAL_CHOICE_WORDS above: remember that this question
            # was asked so the very next answer resolves against it,
            # instead of getting freshly (and wrongly) classified.
            self._pending_rifle_switch = names
            self._pending_rifle_switch_at = time.time()
            if len(names) > MAX_SPOKEN_LIST:
                return f"That matches {len(names)} rifles. {self._rifle_question(names, asked_caliber=False)}"
            return f"That could be {', '.join(names)}. Which one do you mean?"
        added = share_into(self.store, rifle)
        self.store.save()
        self._forget_chat_history()
        switched = f"Switched you over to the {rifle.name}." + self._shared_loads_note(rifle, added)
        if new_load_fields:
            return f"{switched} {self._begin_setup_from_fields('load', new_load_fields)}"
        return switched

    @staticmethod
    def _wind_problem(speed_mph: float, clock_hours: float) -> str | None:
        """Why a spoken wind can't be right, or None. A mis-heard or
        model-invented value ("wind 1000", "15 o'clock") must not quietly
        become the wind every later solution uses."""
        if not (0 <= speed_mph <= _MAX_WIND_MPH):
            return f"{speed_mph:g} miles an hour doesn't sound like a wind speed, so I left the wind alone."
        if not (0 <= clock_hours <= 12):
            return f"{clock_hours:g} o'clock isn't a clock direction, so I left the wind alone."
        return None

    def _set_wind(self, speed_mph: float, clock_hours: float) -> str:
        problem = self._wind_problem(speed_mph, clock_hours)
        if problem:
            return problem
        self.wind = WindCondition(speed_mph=speed_mph, clock_deg=clock_hours * 30.0)
        return f"Got it -- wind's {speed_mph:.0f} mph out of {clock_hours:g} o'clock."

    def _extract_embedded_wind(self, text: str) -> tuple[float, float] | None:
        """See _EMBEDDED_WIND_RE above for why this exists. Returns
        (speed_mph, clock_hours) if a wind clause is found anywhere in
        `text`, else None -- never raises on a malformed clock word,
        since a failed embedded parse should just mean "no wind clause
        here," not break the range request it's embedded in."""
        m = _EMBEDDED_WIND_RE.search(text)
        if not m:
            return None
        clock_raw = m.group(2)
        clock_hours = _CLOCK_WORD_TO_HOUR.get(clock_raw)
        if clock_hours is None:
            clock_hours = float(clock_raw)
        return float(m.group(1)), clock_hours

    def _drop_at_applying_embedded_wind(self, range_yd: float, text: str) -> str:
        """Wraps _drop_at() for the two fast-path range triggers below
        ("drop at X yards" and the bare-yards fallback) -- applies a
        wind clause embedded in the SAME utterance first (see
        _EMBEDDED_WIND_RE above), and prepends a short confirmation
        sentence so the reply itself proves what was actually heard,
        not just the resulting numbers. Directly answers Rick's own
        second complaint ("I don't know that she's actually hearing
        that") the same way _set_wind()'s own reply already does when
        wind is set on its own."""
        embedded = self._extract_embedded_wind(text)
        if embedded is None:
            return self._drop_at(range_yd)
        speed_mph, clock_hours = embedded
        problem = self._wind_problem(speed_mph, clock_hours)
        if problem:
            return f"{problem} {self._drop_at(range_yd)}"
        self.wind = WindCondition(speed_mph=speed_mph, clock_deg=clock_hours * 30.0)
        return f"Wind's {speed_mph:.0f} mph out of {clock_hours:g} o'clock. {self._drop_at(range_yd)}"

    def _update_rifle_fields(self, fields: dict) -> str:
        """Edits fields on the ACTIVE rifle's existing saved profile --
        the one-shot counterpart to the guided setup interview, for
        correcting something already saved rather than adding a new
        rifle. Confirmed live (Addendum 29): before this existed, there
        was genuinely no voice command for this at all, so a spoken
        correction like "change the twist rate to 1:8" just declined
        with "didn't understand" -- which reads exactly like a save that
        silently failed, even though nothing was ever attempted."""
        try:
            rifle = self.store.get_active_rifle()
        except ValueError as exc:
            return str(exc)
        if "click_value" in fields:
            fields = _normalize_click_value(fields, fields.get("reticle_unit") or rifle.reticle_unit)
        valid = {f.name for f in dataclasses.fields(Rifle)} - {"name", "loads", "active_load_name"}
        updates = {k: v for k, v in fields.items() if k in valid and _is_real_value(v)}
        if not updates:
            return "Didn't catch a specific field to change there -- try again?"
        try:
            self.store.update_rifle_fields(rifle.name, **updates)
            self.store.save()
        except (KeyError, ValueError) as exc:
            return str(exc)
        def _describe(k: str, v) -> str:
            # "has suppressor True" reads wrong spoken back verbatim --
            # same reasoning as _extras_summary()'s handling of this field.
            if k == "has_suppressor":
                return "suppressed" if v else "no suppressor"
            return _speak_field(k, v)
        parts = ", ".join(_describe(k, v) for k, v in updates.items())
        return f"Updated -- {parts}."

    def _update_load_fields(self, fields: dict) -> str:
        """Edits fields on the ACTIVE load's existing saved profile --
        the load-level counterpart to _update_rifle_fields() above, for
        correcting something already saved rather than adding a new
        load. Confirmed live (2026-09-07): there was no voice command
        for this at all -- only the rifle-level version existed -- so a
        spoken correction to a saved load's zero distance or velocity
        had nothing to route to, the same silent-non-save risk
        _update_rifle_fields() was built to close, just never closed
        for loads. The actual field-level update/validation/rollback
        (ProfileStore.update_load_fields()) already existed, built for
        the web app's own load-edit form -- this only wires the voice
        layer to that same, already-correct method."""
        try:
            rifle = self.store.get_active_rifle()
            load = rifle.get_active_load()
        except ValueError as exc:
            return str(exc)
        valid = {f.name for f in dataclasses.fields(Load)} - {"name"}
        updates = {k: v for k, v in fields.items() if k in valid and _is_real_value(v)}
        if not updates:
            return "Didn't catch a specific field to change there -- try again?"
        problems = _out_of_range(updates)
        if problems:
            return f"{problems[0].capitalize()}, so I changed nothing. Say it again?"
        try:
            self.store.update_load_fields(rifle.name, load.name, **updates)
            self.store.save()
        except (KeyError, ValueError) as exc:
            return str(exc)
        parts = ", ".join(_speak_field(k, v) for k, v in updates.items())
        return f"Updated -- {parts}."

    def _request_delete_rifle_by_query(self, query: str) -> str:
        """Voice-triggered rifle/pistol delete, matched fuzzily against
        caliber/barrel-length/manufacturer/name (find_rifle_matches()
        casts the same net switch_rifle already relies on) rather than
        requiring the exact stored name -- Rick may not recall or say
        the full name correctly, word order can flip ("5.7x28 11 inch"
        vs "11 inch 5.7x28"), and this is deliberately NOT solved by a
        separate tagging/color field: Rick's own convention is to
        disambiguate identical models (two S&W 5.7x28s, different
        barrels; two Taurus G2Cs, different colors) directly in the
        name, so the fuzzy match against name+caliber+barrel is the
        whole mechanism, not a workaround for a missing field.

        Always reads back the full matched name and asks for
        confirmation before deleting -- never guesses silently on an
        ambiguous match, never fails silently on no match. This is the
        standard shape for any voice-triggered delete now (2026-09-06,
        per Rick's own explicit read-back-to-confirm requirement).

        An empty/filler-only query (bare "delete it", "get rid of this
        rifle") falls back to the active rifle, same as before this
        query-aware version existed."""
        # "Delete that load" names a LOAD. It used to land here as a
        # filler-only rifle query, fall back to the active rifle, and offer
        # to delete the whole rifle and every load on it.
        if re.search(r"\bloads?\b", query.lower()) and not re.search(r"\b(rifle|pistol|gun|handgun)\b", query.lower()):
            return self._request_delete_load_by_query(query)
        matches = self.store.find_rifle_matches(query)
        if matches is None:
            try:
                rifle = self.store.get_active_rifle()
            except ValueError as exc:
                return str(exc)
        elif not matches:
            return (f"I couldn't find anything matching '{query}'. "
                     f"You may need to check the name in Settings.")
        elif len(matches) > MAX_SPOKEN_LIST:
            return (f"That matches {len(matches)} rifles. Say it again with the caliber and barrel length, "
                    f"or a word from its name.")
        elif len(matches) > 1:
            names = [f"the {m.name}" for m in matches]
            listed = " or ".join(names) if len(names) == 2 else ", ".join(names[:-1]) + f", or {names[-1]}"
            return f"That could be {listed}. Which one do you mean?"
        else:
            rifle = matches[0]
        self._pending_delete = rifle.name
        self._pending_delete_load = None
        self._pending_delete_at = time.time()
        return f"Delete the {rifle.name}, and all its loads? This can't be undone."

    def _request_delete_load_by_query(self, query: str) -> str:
        """Voice delete of ONE load on the active rifle, same read-back-
        then-confirm shape as the rifle delete. A query with nothing
        identifying in it ("that load", "this load") means the active
        load."""
        try:
            rifle = self.store.get_active_rifle()
        except ValueError as exc:
            return str(exc)
        matches = rifle.find_load_matches(query)
        if matches is None:
            try:
                load = rifle.get_active_load()
            except ValueError as exc:
                return str(exc)
        elif not matches:
            return (f"I couldn't find a load matching '{query}' on the {rifle.name}. "
                    f"You may need to check the name in Settings.")
        elif len(matches) > 1:
            return f"That could be {', '.join(m.name for m in matches)}. Say delete and the full load name."
        else:
            load = matches[0]
        self._pending_delete = rifle.name
        self._pending_delete_load = load.name
        self._pending_delete_at = time.time()
        return f"Delete the {load.name} load from the {rifle.name}? This can't be undone."

    def _handle_delete_confirm(self, text: str) -> str:
        """A delete can't be undone, so the yes has to be a clear one: it
        must LEAD the reply, and nothing in the reply may pull the other
        way. This used to accept "right" or "correct" anywhere in the
        sentence, so "all right, hold on" deleted a rifle and its loads."""
        low = text.lower().strip()
        rifle_name, load_name = self._pending_delete, self._pending_delete_load
        self._pending_delete = None
        self._pending_delete_load = None
        if not _CONFIRM_DELETE_YES_RE.match(low) or _DELETE_HESITATION_RE.search(low):
            return "Okay, keeping it."
        try:
            if load_name is not None:
                self.store.delete_load(rifle_name, load_name)
            else:
                self.store.delete_rifle(rifle_name)
        except KeyError:
            return "I couldn't find that anymore, so nothing was deleted."
        self.store.save()
        self._forget_chat_history()
        return f"Deleted the {load_name} load." if load_name is not None else f"Deleted the {rifle_name}."

    # Guided load/rifle setup -- a stateful, multi-turn interview. See
    # _SetupSession above: nothing gets written to the store until the
    # shooter explicitly confirms the read-back summary.

    def _start_setup(self, kind: str, original_text: str = "") -> str:
        # Pre-fill from the SAME utterance that triggered this, e.g.
        # "let's set up a new rifle, the 9mm PCC" or "new load, 110s at
        # 24 grains of Lil'Gun, zero at 50" -- extract_setup_fields()
        # already handles multi-field extraction fine (it's used every
        # turn once the interview is running), it just never used to run
        # on the triggering utterance itself, so anything said in that
        # same breath beyond "start a new X" was silently discarded and
        # asked for again a moment later. Confirmed live in testing: a
        # rifle name stated in the trigger utterance got re-asked for.
        fields = extract_setup_fields(original_text, kind, asking_about=None) if original_text else {}
        intro = "Alright, let's set up a new load." if kind == "load" else "Alright, let's set up a new rifle."
        return f"{intro} {self._begin_setup_from_fields(kind, fields)}"

    def _request_start_setup(self, kind: str, original_text: str = "") -> str:
        """Confirmation gate in front of _start_setup(), used only by the
        LLM-dispatched start_load_setup/start_rifle_setup tool calls
        (_dispatch_intent), never by handle()'s own deterministic "let's
        set up a new load/rifle" fast-path regex above, which is already
        unambiguous and starts immediately as before. Same reasoning and
        pattern as _request_start_calibration() (2026-09-06, Rick's own
        follow-up ask to extend that gate here too): a guided setup
        interview is just as modal as calibration once running, so an
        accidental LLM-dispatched entry is just as disruptive. Field
        pre-fill from original_text is deferred until confirmed, not run
        speculatively before knowing this is really wanted -- the text
        itself is stashed so it can still feed extract_setup_fields()
        once the shooter says yes, exactly as it would have immediately
        under the old unconfirmed path."""
        self._pending_setup_kind = kind
        self._pending_setup_text = original_text
        self._pending_setup_at = time.time()
        noun = "load" if kind == "load" else "rifle"
        return f"Set up a new {noun}? Say yes to begin."

    def _handle_setup_start_confirm(self, text: str) -> str:
        low = text.lower().strip()
        kind = self._pending_setup_kind
        original_text = self._pending_setup_text
        self._pending_setup_kind = None
        self._pending_setup_text = ""
        if _CONFIRM_YES_WORD_RE.match(low) or (
            re.search(r"\b(correct|right)\b", low) and not _NEGATED_CONFIRM_RE.search(low)
        ):
            return self._start_setup(kind, original_text)
        noun = "load" if kind == "load" else "rifle"
        return f"Okay, not setting up a new {noun}."

    def _begin_setup_from_fields(self, kind: str, fields: dict) -> str:
        """Starts a new load/rifle setup pre-filled with already-known
        field values, and returns the first prompt for whatever's still
        actually missing -- or the confirmation summary if nothing is.
        Shared by _start_setup() (fields volunteered in the utterance
        that triggered the setup) and _switch_rifle() (a plain rifle
        switch that also describes a brand new load in the same breath,
        e.g. "switching to the 300 blackout, first load is the 110s at
        24 grains of Lil Gun, zero at 50" -- confirmed live that this
        used to just switch rifles and silently drop the load info)."""
        self._setup = _SetupSession(kind)
        valid = {f.name for f in dataclasses.fields(Load if kind == "load" else Rifle)}
        if kind == "rifle":
            valid = valid | {"click_value"}
        if fields:
            self._setup.draft.update({k: v for k, v in fields.items() if k in valid and _is_real_value(v)})

        missing = self._next_field_to_ask()
        if missing is None:
            self._setup.confirming = True
            return self._setup_summary()
        if self._setup.draft:
            captured = [str(v) for v in self._setup.draft.values()]
            return f"Got it -- {', '.join(captured)}. {self._prompt_for(missing)}"
        return self._prompt_for(missing)

    def _next_field_to_ask(self) -> str | None:
        """Required fields first (can't be skipped), then every remaining
        optional field the manual Setup form has, in order -- skipped or
        already-filled ones are passed over. None once both are exhausted,
        meaning it's time to read back the summary.

        A new rifle without a name yet is asked its caliber and barrel
        length first (both skippable), and -- when another rifle already
        has that caliber and length -- its maker or action ("_maker"), so
        the name question can offer one built from them (Rick,
        2026-11-16)."""
        d, skipped = self._setup.draft, self._setup.skipped
        if self._setup.kind == "rifle" and d.get("name") in (None, ""):
            if "caliber" not in skipped and d.get("caliber") in (None, ""):
                return "caliber"
            if d.get("caliber") and "barrel_length_in" not in skipped and d.get("barrel_length_in") in (None, ""):
                return "barrel_length_in"
            # Always offered now, not only on a clash (Rick, 2026-11-25): a
            # third detail -- maker, "fluted", "left-handed" -- so with ~20
            # rifles the name says which one it is. "Skip" leaves it off.
            if d.get("caliber") and "_maker" not in skipped and not d.get("_maker"):
                return "_maker"
        required = _LOAD_REQUIRED if self._setup.kind == "load" else _RIFLE_REQUIRED
        for field in required:
            if self._setup.draft.get(field) in (None, ""):
                return field
        extras = (_LOAD_EXTRA_FIELDS if self._setup.kind == "load"
                  else _rifle_extra_fields(self._setup.draft.get("optic_type", ""),
                                            self._setup.draft.get("has_suppressor", False)))
        for field in extras:
            if field in self._setup.skipped:
                continue
            # click_value_mrad is stored raw, as "click_value", until
            # _finalize_setup() converts it precisely -- see
            # _normalize_click_value()'s docstring for why that
            # conversion can't happen turn-by-turn.
            if field == "click_value_mrad" and self._setup.draft.get("click_value") not in (None, ""):
                continue
            if self._setup.draft.get(field) in (None, ""):
                return field
        return None

    def _draft_barrel(self) -> float | None:
        try:
            value = self._setup.draft.get("barrel_length_in")
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _suggested_setup_name(self) -> str | None:
        """'338 24-inch' for the rifle being set up, unless he turned the
        offer down ("no") or there's no caliber to build it from."""
        d = self._setup.draft
        if self._setup.kind != "rifle" or "_name_offer" in self._setup.skipped or not d.get("caliber"):
            return None
        return suggest_name(str(d["caliber"]), self._draft_barrel(), list(self.store.rifles.values()),
                            maker=d.get("_maker", ""), always_maker=True)

    def _setup_next_prompt(self) -> str:
        missing = self._next_field_to_ask()
        if missing is None:
            self._setup.confirming = True
            return self._setup_summary()
        return self._prompt_for(missing)

    def _prompt_for(self, field: str) -> str:
        if field == "_maker":
            base = name_base(str(self._setup.draft["caliber"]), self._draft_barrel())
            if needs_maker(str(self._setup.draft["caliber"]), self._draft_barrel(),
                           list(self.store.rifles.values())):
                return (f"You already have a {base}. What sets this one apart -- "
                        f"a maker like Faxon or Ruger, fluted, left-handed?")
            return ("Anything else to tell it apart -- a maker like Faxon or Ruger, "
                    "fluted, left-handed? Or say skip.")
        if field == "name" and (suggestion := self._suggested_setup_name()):
            return f"How about '{suggestion}'? Say yes, or say the name you want."
        prompts = _LOAD_PROMPTS if self._setup.kind == "load" else _RIFLE_PROMPTS
        extra_prompts = _LOAD_EXTRA_PROMPTS if self._setup.kind == "load" else _RIFLE_EXTRA_PROMPTS
        return prompts.get(field) or extra_prompts[field]

    def _extras_summary(self) -> str:
        d = self._setup.draft
        extra_fields = (_LOAD_EXTRA_FIELDS if self._setup.kind == "load"
                        else _rifle_extra_fields(d.get("optic_type", ""), d.get("has_suppressor", False)))
        parts = []
        for f in extra_fields:
            # click_value_mrad is stored raw, as "click_value", until
            # _finalize_setup() converts it -- speak back whatever's
            # actually there (the shooter's own stated number, before
            # conversion happens) rather than showing nothing.
            v = d.get("click_value") if f == "click_value_mrad" else d.get(f)
            if f == "has_suppressor":
                # "True"/"False" spoken back verbatim reads wrong -- and a
                # plain "no suppressor" isn't worth calling out, same as
                # any other unset/empty field here.
                if v:
                    parts.append("suppressed")
                continue
            if v not in (None, ""):
                parts.append(_speak_field(f, v) if f != "click_value_mrad" else f"click value {v:g}")
        return f" Also got: {', '.join(parts)}." if parts else ""

    def _setup_summary(self) -> str:
        d = self._setup.draft
        if self._setup.kind == "load":
            base = (f"Here's what I've got -- {d['name']}: {d['bullet_weight_gr']:g} grain, "
                    f"ballistic coefficient {d['bc']}, {d['drag_model']} drag model, "
                    f"{d['muzzle_velocity_fps']:.0f} feet per second, "
                    f"zeroed at {d['zero_distance_yd']:g} yards.")
        else:
            base = f"Here's what I've got -- {d['name']}, scope height {d['scope_height_in']:g} inches."
        return f"{base}{self._extras_summary()} Sound right?"

    def _finalize_setup(self) -> str:
        d = self._setup.draft
        kind = self._setup.kind
        try:
            if kind == "load":
                valid = {f.name for f in dataclasses.fields(Load)}
                load = Load(**{k: v for k, v in d.items() if k in valid})
                rifle = self.store.get_active_rifle()
                rifle.add_load(load, make_active=True)
                # Shared by caliber: the other rifles get it too, each with
                # a speed estimated for its barrel (2026-11-16).
                others = share_load(self.store, rifle, load)
                self.store.save()
                self._setup = None
                self._forget_chat_history()
                reply = f"Saved -- you're on the {load.name} now."
                if others:
                    where = short_list([f"the {n}" for n in others], "and") or f"your other {len(others)} rifles"
                    reply += f" Also added to {where}, with speeds estimated for barrel length."
                return reply
            # The one authoritative point click_value gets converted to
            # true mrad -- see _normalize_click_value()'s docstring.
            # Deliberately not done turn-by-turn: reticle_unit is asked
            # right before click value in the normal flow, but a shooter
            # can volunteer fields out of order, and converting against a
            # not-yet-known unit (silently defaulting to "no conversion
            # needed") is exactly the bug this fix closes. By this point
            # reticle_unit is either genuinely final or genuinely never
            # stated (Rifle's own MRAD default applies either way).
            d = _normalize_click_value(d, d.get("reticle_unit") or "MRAD")
            valid = {f.name for f in dataclasses.fields(Rifle)}
            rifle = Rifle(**{k: v for k, v in d.items() if k in valid})
            self.store.add_rifle(rifle, make_active=True)
            added = share_into(self.store, rifle)
            self.store.save()
            self._setup = None
            self._forget_chat_history()
            return f"Saved -- switched you to the {rifle.name}." + self._shared_loads_note(rifle, added)
        except (ValueError, TypeError) as exc:
            # Deliberately don't clear self._setup here -- the draft is
            # still good except for whatever's wrong, so the interview
            # stays open and the next utterance is treated as a
            # correction rather than forcing a restart from scratch.
            return f"That didn't work -- {exc}. What should I fix?"

    def _handle_setup_turn(self, text: str) -> str:
        low = text.lower().strip()

        if re.match(r"^(cancel|never ?mind|stop|abort|forget it|quit|exit)\b", low):
            kind = self._setup.kind
            self._setup = None
            return f"Okay, scrapped the new {kind}. Nothing saved."

        # Backing out in natural words (see _SETUP_ABANDON_RE). "Start over"
        # restarts the same kind; the rest scrap the draft. Short utterances
        # only, except that at the "Sound right?" step "new load"/"new rifle"
        # of the same kind can only mean start over.
        if len(low.split()) <= _SETUP_BACKOUT_MAX_WORDS:
            kind = self._setup.kind
            if _SETUP_RESTART_RE.search(low) or (
                self._setup.confirming and (m := _SETUP_NEW_SAME_KIND_RE.match(low)) and m.group(1) == kind
            ):
                self._setup = None
                return f"Okay, starting the {kind} over. " + self._start_setup(kind).replace("Alright, ", "", 1)
            if _SETUP_ABANDON_RE.search(low):
                self._setup = None
                return f"Okay, scrapped the new {kind}. Nothing saved."

        if self._setup.confirming:
            no_m = _CONFIRM_NO_RE.match(low)
            if no_m:
                self._setup.confirming = False
                # No correction stated in the same breath -- ask, rather than
                # guess. If they *did* say more ("no, make the zero 50
                # yards"), fall through below and extract from the full
                # utterance instead of just acknowledging and losing it.
                if not no_m.group(3).strip():
                    return "Okay, what needs to change?"
            elif _NEGATED_CONFIRM_RE.search(low):
                # Rejection phrased mid-sentence rather than as the first
                # word ("that's not correct") -- the correction text (if
                # any) isn't cleanly separable here, so ask rather than
                # guess, same as the bare "no" case above.
                self._setup.confirming = False
                return "Okay, what needs to change?"
            elif _CONFIRM_YES_WORD_RE.match(low) or re.search(r"\b(correct|right)\b", low):
                return self._finalize_setup()

        # The name built from caliber and barrel length (see
        # _next_field_to_ask): "yes" takes the offered name, a bare "no"
        # asks for his own, and anything else is his own name, read below.
        current_field = self._next_field_to_ask()
        if current_field == "_maker" and re.match(r"^(?:(?:no|okay|ok|actually)[,.]?\s+)?(?:just\s+)?(?:call|name) (?:it|this)\b", low):
            # His own name said at the third-detail question: take it as the name.
            self._setup.skipped.add("_maker")
            self._setup.draft["name"] = _spoken_name(text)
            self._setup.failed_attempts = 0
            return self._setup_next_prompt()
        if current_field == "_maker" and not _SKIP_RE.match(low):
            maker = clean_maker(text)
            if maker:
                self._setup.draft["_maker"] = maker
                self._setup.failed_attempts = 0
                return self._setup_next_prompt()
        if current_field == "name" and (suggestion := self._suggested_setup_name()):
            no_m = _CONFIRM_NO_RE.match(low)
            if _NAME_OFFER_YES_RE.match(low) and not _NEGATED_CONFIRM_RE.search(low):
                self._setup.draft["name"] = suggestion
                self._setup.failed_attempts = 0
                return self._setup_next_prompt()
            if no_m and not no_m.group(3).strip():
                self._setup.skipped.add("_name_offer")
                return "Okay, what do you want to call it?"

        # "Skip" only applies to whichever optional field is currently
        # being asked -- required fields can't be skipped, since there's
        # nothing to save without them.
        required = _LOAD_REQUIRED if self._setup.kind == "load" else _RIFLE_REQUIRED
        if current_field is not None and _SKIP_RE.match(low):
            if current_field in required:
                return f"I need that one to save this {self._setup.kind} -- {self._prompt_for(current_field)}"
            self._setup.skipped.add(current_field)
            self._setup.failed_attempts = 0
            nxt = self._next_field_to_ask()
            if nxt is None:
                self._setup.confirming = True
                return self._setup_summary()
            return self._prompt_for(nxt)

        fields = extract_setup_fields(text, self._setup.kind, asking_about=current_field)
        valid = {f.name for f in dataclasses.fields(Load if self._setup.kind == "load" else Rifle)}
        if self._setup.kind == "rifle":
            valid = valid | {"click_value"}
        before = dict(self._setup.draft)
        implausible: list[str] = []
        if fields:
            accepted = {k: v for k, v in fields.items() if k in valid and _is_real_value(v)}
            # A mis-transcribed number ("one oh seven" -> 1.07) is dropped
            # here, before it can reach the draft, and asked about instead.
            implausible = _out_of_range(accepted)
            for name in [n for n in accepted if _out_of_range({n: accepted[n]})]:
                del accepted[name]
            self._setup.draft.update(accepted)

        # "No progress" -- not just "fields came back empty" -- is the real
        # failure signal: a correction that overwrites an existing field
        # with the same key ("no, actually zero it at 50 yards") must not
        # count as a failure just because the draft's size didn't grow.
        if self._setup.draft == before:
            self._setup.failed_attempts += 1
            if self._setup.failed_attempts >= _MAX_FAILED_ATTEMPTS:
                kind = self._setup.kind
                self._setup = None
                return (f"Having trouble understanding you -- stopping the {kind} setup for now. "
                        f"Say 'new {kind}' when you want to try again.")
            if implausible:
                return f"{implausible[0].capitalize()}. Say it again?"
            return "Didn't catch any details there -- try again?"
        self._setup.failed_attempts = 0

        missing = self._next_field_to_ask()
        if missing:
            self._setup.confirming = False
            # Real progress happened, but not on the specific field just
            # asked about (e.g. asked for a name, got a caliber instead) --
            # confirmed live (Addendum 27): silently re-asking the exact
            # same question reads as "didn't understand at all" even
            # though something real was captured. Naming what was heard
            # makes clear the utterance registered.
            if current_field is not None and self._setup.draft.get(current_field) in (None, ""):
                newly_captured = [str(v) for k, v in self._setup.draft.items() if k not in before]
                if newly_captured:
                    return f"Got it -- {', '.join(newly_captured)}. {self._prompt_for(missing)}"
            return self._prompt_for(missing)

        self._setup.confirming = True
        return self._setup_summary()

    # Chronograph calibration -- live-fire tone throughout (terse, numeric):
    # this runs mid-string, at the line, same as _drop_at()/_solve_angle().

    def _start_calibration(self) -> str:
        try:
            _, rifle, load = self.solver()
        except ValueError as exc:
            return str(exc)
        self._calibration = _CalibrationSession(rifle.name, load.name)
        return (f"Calibration started, {load.name}. Book velocity {load.muzzle_velocity_fps:.0f}. "
                f"Read me shots.")

    def _request_start_calibration(self) -> str:
        """Confirmation gate in front of _start_calibration(), used only
        by the LLM-dispatched start_calibration tool call (_dispatch_intent),
        never by handle()'s own deterministic "start calibration"/"chrono
        this" fast-path regex above, which is already unambiguous and
        starts immediately as before. Added 2026-09-06 after a wind-
        adjustment utterance mid-solution was confirmed live to
        occasionally get classified as start_calibration instead of
        set_wind -- tool_choice="auto" lets the model choose ANY tool
        for ANY utterance, and once calibration actually starts it's
        modal (every later utterance becomes a shot reading unless it
        hits an exact interrupt word), which is a much more disruptive
        failure than most other wrong-tool mistakes this session turned
        up. Asking first costs one extra turn on a genuine calibration
        request but costs nothing on a false one -- "no"/anything else
        just cancels with no session ever created."""
        try:
            _, rifle, load = self.solver()
        except ValueError as exc:
            return str(exc)
        self._pending_calibration_start = True
        self._pending_calibration_start_at = time.time()
        return f"Start a calibration session for the {load.name}? Say yes to begin."

    def _handle_calibration_start_confirm(self, text: str) -> str:
        low = text.lower().strip()
        self._pending_calibration_start = False
        if _CONFIRM_YES_WORD_RE.match(low) or (
            re.search(r"\b(correct|right)\b", low) and not _NEGATED_CONFIRM_RE.search(low)
        ):
            return self._start_calibration()
        return "Okay, not starting calibration."

    def _calibration_stats(self) -> tuple[float, float]:
        shots = self._calibration.shots
        avg = sum(shots) / len(shots)
        spread = max(shots) - min(shots) if len(shots) > 1 else 0.0
        return avg, spread

    def _shot_problem(self, shot_fps: float) -> str | None:
        """Why a spoken reading can't be a real chronograph shot, or None.
        The real 2026-09-23 test recorded "Distance 400 yards" as a 400 fps
        shot and the shooter then saved the resulting 2,358 fps average as
        the load's velocity. A reading is refused if it's outside the
        plausible range at all, or wildly off the book velocity or the shots
        already read -- never merely flagged and kept."""
        if not (_MIN_PLAUSIBLE_FPS <= shot_fps <= _MAX_PLAUSIBLE_FPS):
            return f"{shot_fps:g} doesn't sound like a velocity, so I didn't log it."
        anchors = []
        try:
            _, _, load = self.solver()
            anchors.append(("the book velocity", load.muzzle_velocity_fps))
        except ValueError:
            pass
        if len(self._calibration.shots) >= 2:
            anchors.append(("your other shots", sum(self._calibration.shots) / len(self._calibration.shots)))
        for label, reference in anchors:
            if reference and not (0.5 * reference <= shot_fps <= 2.0 * reference):
                return (f"{shot_fps:g} is way off {label}, {reference:.0f}, so I didn't log it. "
                        f"Say it again if that's right.")
        return None

    def _record_shot(self, shot_fps: float) -> str:
        problem = self._shot_problem(shot_fps)
        if problem:
            return problem
        prior = self._calibration.shots
        outlier_note = ""
        # Flag only a genuinely dramatic reading, not ordinary shot-to-shot
        # spread: needs both several fps of statistical support (>2 stdev
        # of the shots so far) AND a real-world-meaningful gap (>40 fps) --
        # a tiny sample's stdev is too noisy to trust alone, and 2 stdev of
        # a very tight string can be just a few fps.
        if len(prior) >= 3:
            mean = sum(prior) / len(prior)
            stdev = (sum((s - mean) ** 2 for s in prior) / len(prior)) ** 0.5
            deviation = abs(shot_fps - mean)
            if deviation > 40 and deviation > 2 * stdev:
                outlier_note = " -- that one's an outlier"
        self._calibration.shots.append(shot_fps)
        self._calibration.failed_attempts = 0
        avg, _ = self._calibration_stats()
        return f"Shot {len(self._calibration.shots)}, {shot_fps:.0f}{outlier_note}. Average {avg:.0f}."

    def _finalize_calibration(self) -> str:
        avg, spread = self._calibration_stats()
        n = len(self._calibration.shots)
        # Refuse to save an average that obviously contains a bad reading.
        if avg and spread / avg > _MAX_TRUSTED_SPREAD_FRACTION:
            self._calibration.confirming = False
            return (f"Not saving -- a spread of {spread:.0f} on an average of {avg:.0f} means a bad reading "
                    f"got in. Say discard that to drop the last shot, or cancel to throw the session out.")
        load = self.store.update_load_velocity(
            self._calibration.rifle_name, self._calibration.load_name, avg,
        )
        chrono_note = f"Chrono-verified: {n} shots, avg {avg:.0f} fps, spread {spread:.0f} fps."
        load.notes = f"{load.notes} {chrono_note}".strip() if load.notes else chrono_note
        self.store.save()
        self._calibration = None
        self._forget_chat_history()
        return f"Saved -- {load.name} is now {avg:.0f} feet per second."

    def _handle_calibration_turn(self, text: str) -> str:
        low = text.lower().strip()

        if re.match(r"^(cancel|never ?mind|abort)\b", low):
            self._calibration = None
            return "Calibration cancelled. Nothing saved."

        if self._calibration.confirming:
            # Same widened confirmation matching as setup's confirming
            # block (Addendum 28) -- the same class of bug (narrow
            # anchored-only patterns missing natural phrasing like "that
            # is correct") applies here too, fixed proactively rather
            # than waiting for it to be hit live separately.
            if _CONFIRM_NO_RE.match(low) or re.match(r"^not now\b", low) or _NEGATED_CONFIRM_RE.search(low):
                self._calibration = None
                return "Discarded. Nothing saved."
            if _CONFIRM_YES_WORD_RE.match(low) or re.search(r"\b(correct|right)\b", low):
                return self._finalize_calibration()
            self._calibration.confirming = False
            # Falls through -- most likely one more shot came in after
            # "end calibration" was said a beat too early.

        # A distance is not a shot (real test, 2026-09-23: "Distance 400
        # yards" was logged as a 400 fps shot). Checked before the number
        # match below, and not counted as a failed attempt -- it's a
        # perfectly clear request that just isn't a velocity.
        if _DISTANCE_MENTION_RE.search(low) and re.search(r"\d", low):
            self._calibration.failed_attempts = 0
            return ("That sounds like a distance, not a velocity. Read me the next shot, "
                    "or say end calibration first.")

        # Unanchored (2026-09-07, was re.match(r"^...") -- anchoring to
        # the very start missed "That's all, finish shooting.", a real
        # utterance that says this plainly but doesn't lead with it).
        if _DONE_SIGNAL_RE.search(low):
            return self._request_end_calibration()

        if re.search(r"\baverage\b", low):
            self._calibration.failed_attempts = 0
            if not self._calibration.shots:
                return "No shots recorded yet."
            avg, spread = self._calibration_stats()
            return f"{len(self._calibration.shots)} shots, average {avg:.0f}, spread {spread:.0f}."

        if re.search(r"\b(discard|throw out|toss|scratch that|bad (reading|shot))\b", low):
            return self._discard_last_shot()

        # \b on both sides -- found live (2026-09-07): the bare version
        # matched digits embedded INSIDE an unrelated alphanumeric token,
        # specifically "335" out of "H335" (a powder name), logging a
        # bogus 335fps shot reading every time the powder name was
        # mentioned mid-calibration and corrupting the running average.
        # \b requires a transition between a word and non-word character;
        # "h" and "3" are both word characters, so \b\d never matches
        # partway through "h335" the way the unanchored version did.
        m = re.search(r"\b(\d{3,5}(?:\.\d+)?)\b", low)
        if m:
            return self._record_shot(float(m.group(1)))

        # Live-tested (2026-09-05): natural ways of signaling "done reading
        # shots" vary far more than the anchored regex above ever will
        # ("that's ten shots", "I think that's good", "that's enough") --
        # every one of those used to land here and just say "didn't catch
        # a number," identically to genuine noise/silence. Same fast-path-
        # then-LLM-fallback pattern extract_intent() already uses elsewhere,
        # applied to the one modal flow that didn't have it yet.
        result = classify_calibration_turn(text)
        # Accepts either a bare name (older callers/stubs) or (name, args).
        classification, class_args = result if isinstance(result, tuple) else (result, {})
        if classification == "record_shot":
            # A reading said in words ("twenty-seven fifty") or split
            # ("27-25") that no digit regex can see -- the model only
            # transcribes it to a number; the same plausibility gate as any
            # typed reading decides whether it's accepted.
            try:
                shot = float(class_args.get("velocity_fps"))
            except (TypeError, ValueError):
                shot = None
            if shot is not None:
                self._calibration.failed_attempts = 0
                return self._record_shot(shot)
        if classification == "end_calibration":
            return self._request_end_calibration()
        if classification == "discard_last_shot":
            return self._discard_last_shot()
        if classification == "cancel_calibration":
            self._calibration = None
            return "Calibration cancelled. Nothing saved."

        # "unclear", or None on an outright API failure -- same "give up
        # after repeated genuine failures" backstop as before.
        self._calibration.failed_attempts += 1
        if self._calibration.failed_attempts >= _MAX_FAILED_ATTEMPTS:
            self._calibration = None
            # Wording note (2026-09-05): "hearing shots" reads as acoustic
            # gunshot detection, which doesn't exist -- this only ever
            # means "couldn't parse what you said as a number, a control
            # phrase, or an end-of-string signal." Reworded after Rick
            # asked, live, whether real audio shot-detection was involved.
            return "Having trouble understanding the shot readings -- calibration stopped. Say 'start calibration' to try again."
        return "Didn't catch a number there -- try again?"

    def _request_end_calibration(self) -> str:
        if not self._calibration.shots:
            return "No shots recorded yet -- read me at least one first."
        self._calibration.confirming = True
        avg, spread = self._calibration_stats()
        warning = ""
        if avg and spread / avg > _WARN_SPREAD_FRACTION:
            warning = " That spread is wide -- if a reading was a mistake, say discard that first."
        return (f"{len(self._calibration.shots)} shots, average {avg:.0f}, spread {spread:.0f}.{warning} "
                f"Save as the new velocity for the {self._calibration.load_name}?")

    def _discard_last_shot(self) -> str:
        self._calibration.failed_attempts = 0
        if not self._calibration.shots:
            return "No shots to discard yet."
        removed = self._calibration.shots.pop()
        if not self._calibration.shots:
            return f"Tossed {removed:.0f}. No shots left."
        avg, _ = self._calibration_stats()
        return f"Tossed {removed:.0f}. Average {avg:.0f}."

    # ------------------------------------------------------------------
    # Session Mode tracker (component 2, 2026-09-19)
    #
    # The LLM only REPORTS what was narrated (intent.py's
    # log_session_observation); everything below is deterministic and has
    # the final say -- which saved rifle/load a spoken name actually
    # matches (unique match only, else ask), whether a number is a
    # plausible velocity, and what gets logged. Nothing here writes to a
    # saved load's velocity: readings only ever accumulate in the
    # session log until an explicit, confirmed "save velocities".

    def _session_context(self) -> dict:
        rifles = {name: list(r.loads.keys()) for name, r in self.store.rifles.items()}
        active_rifle = active_load = None
        try:
            rifle = self.store.get_active_rifle()
            active_rifle, active_load = rifle.name, rifle.active_load_name
        except ValueError:
            pass
        last_reading = None
        if self._session_log is not None and self._session_log.readings:
            last = self._session_log.readings[-1]
            last_reading = {"fps": last["fps"], "rifle": last["rifle"], "load": last["load"],
                            "count": len(self._session_log.readings)}
        return {"rifles": rifles, "active_rifle": active_rifle, "active_load": active_load,
                "last_reading": last_reading}

    def _short_load_label(self, rifle_name: str, load_name: str, multiple_rifles: bool) -> str:
        return f"{load_name} on the {rifle_name}" if multiple_rifles else load_name

    def _apply_session_observation(self, args: dict, original_text: str) -> str:
        if self._session_log is None:
            self._session_log = _SessionLog()
        log = self._session_log
        log.last_activity = time.time()

        rifle_q = str(args.get("rifle_query") or "").strip()
        load_q = str(args.get("load_query") or "").strip()
        velocities: list[float] = []
        rejected: list[float] = []
        for v in args.get("velocities_fps") or []:
            try:
                fps = float(v)
            except (TypeError, ValueError):
                continue
            (velocities if _MIN_PLAUSIBLE_FPS <= fps <= _MAX_PLAUSIBLE_FPS else rejected).append(fps)

        notes: list[str] = []

        # --- context switch: rifle -------------------------------------
        rifle_changed = False
        if rifle_q:
            matches = self.store.find_rifle_matches(rifle_q) or []
            if not matches:
                dropped = (f" I didn't log those {len(velocities)} readings." if velocities else "")
                return (f"I don't have a rifle saved matching '{rifle_q}'.{dropped} "
                        f"{self._request_start_setup('rifle', original_text)}")
            if len(matches) > 1:
                names = [r.name for r in matches]
                self._pending_rifle_switch = names
                self._pending_rifle_switch_at = time.time()
                if velocities and load_q:
                    # A load was named too, and this rifle answer alone
                    # wouldn't settle which load the readings belong to --
                    # holding them would risk landing on the wrong one.
                    held = f" I didn't log those {len(velocities)} readings, so read them again once we're on the right load."
                elif velocities:
                    log.hold(velocities)
                    held = f" I'm holding those {len(velocities)} readings."
                else:
                    held = ""
                if len(names) > MAX_SPOKEN_LIST:
                    return (f"That matches {len(names)} rifles.{held} "
                            f"{self._rifle_question(names, asked_caliber=False)}")
                return f"That could be {', '.join(names)}.{held} Which one do you mean?"
            if matches[0].name != self.store.get_active_rifle().name:
                self.store.set_active_rifle(matches[0].name)
                self.store.save()
                notes.append(f"{matches[0].name}.")
                rifle_changed = True

        # --- context switch: load --------------------------------------
        try:
            rifle = self.store.get_active_rifle()
        except ValueError:
            return "No active rifle yet -- set one up first."
        if load_q:
            load_matches = rifle.find_load_matches(load_q) or []
            if not load_matches:
                dropped = (f" I didn't log those {len(velocities)} readings." if velocities else "")
                return (f"I don't have a load matching '{load_q}' on the {rifle.name}.{dropped} "
                        f"{self._request_start_setup('load', original_text)}")
            if len(load_matches) > 1:
                names = [m.name for m in load_matches]
                log.hold(velocities)
                self._pending_load_switch = names
                self._pending_load_switch_at = time.time()
                held = f" I'm holding those {len(velocities)} readings." if velocities else ""
                if len(names) > MAX_SPOKEN_LIST:
                    return f"That matches {len(names)} loads.{held} {which_load_question(load_matches, rifle.name)}"
                return f"That could be {', '.join(names)}.{held} Which one do you want?"
            if load_matches[0].name != rifle.active_load_name:
                self.store.set_active_load(load_matches[0].name)
                self.store.save()
                notes.append(f"{load_matches[0].name}.")

        # --- corrections to the most recent reading --------------------
        wants_correction = bool(args.get("discard_last_reading")) or args.get("replace_last_reading_fps") is not None
        if wants_correction and _EARLIER_READING_REF_RE.search(original_text.lower()):
            notes.append("I can only correct the most recent reading -- say 'that last one was' and the "
                         "number, or 'scratch that'. I left everything as it was.")
            args = {k: v for k, v in args.items()
                    if k not in ("discard_last_reading", "replace_last_reading_fps")}
        if args.get("discard_last_reading"):
            if log.readings:
                removed = log.readings.pop()
                notes.append(f"Tossed {removed['fps']:.0f}.")
            else:
                notes.append("Nothing to toss yet.")
        replacement = args.get("replace_last_reading_fps")
        if replacement is not None:
            try:
                new_fps = float(replacement)
            except (TypeError, ValueError):
                new_fps = None
            if new_fps is None or not (_MIN_PLAUSIBLE_FPS <= new_fps <= _MAX_PLAUSIBLE_FPS):
                notes.append("That corrected number doesn't sound like a velocity, so I left the last reading alone.")
            elif not log.readings:
                notes.append("No reading to correct yet.")
            else:
                old = log.readings[-1]["fps"]
                log.readings[-1]["fps"] = new_fps
                notes.append(f"Changed {old:.0f} to {new_fps:.0f}.")

        # A different rifle with several loads and none named: the rifle's
        # currently-active load is a guess at best, so hold the readings
        # and ask which load rather than log them somewhere possibly wrong.
        if velocities and rifle_changed and not load_q and len(rifle.loads) > 1:
            names = list(rifle.loads.keys())
            log.hold(velocities)
            self._pending_load_switch = names
            self._pending_load_switch_at = time.time()
            listed = short_list(names)
            notes.append(f"Which load are those {len(velocities)} readings on -- {listed}?" if listed else
                         f"Which load are those {len(velocities)} readings on? "
                         f"{which_load_question(list(rifle.loads.values()), rifle.name)}")
            velocities = []

        # --- log new readings against the (now resolved) rifle/load ----
        if velocities:
            load_name = rifle.active_load_name
            if load_name is None or load_name not in rifle.loads:
                log.hold(velocities)
                notes.append(f"No load selected on the {rifle.name}, so I'm holding {len(velocities)} readings -- which load?")
            else:
                prior = [r["fps"] for r in log.readings if r["rifle"] == rifle.name and r["load"] == load_name]
                for fps in velocities:
                    outlier = ""
                    if len(prior) >= 3:
                        mean = sum(prior) / len(prior)
                        stdev = (sum((s - mean) ** 2 for s in prior) / len(prior)) ** 0.5
                        deviation = abs(fps - mean)
                        if deviation > 40 and deviation > 2 * stdev:
                            outlier = " -- that one's an outlier"
                    log.readings.append({"rifle": rifle.name, "load": load_name, "fps": fps})
                    prior.append(fps)
                    notes.append(f"{fps:.0f}, shot {len(prior)}{outlier}.")
        if rejected:
            spoken = ", ".join(f"{r:g}" for r in rejected)
            notes.append(f"I heard {spoken} but that doesn't sound like a velocity, so I didn't log it.")

        if not notes:
            return "Got it."
        return " ".join(notes)

    def _flush_unassigned_velocities(self) -> str:
        """Attaches readings held during a rifle/load disambiguation to
        whatever pairing is now active -- called only right after the
        shooter's answer actually resolved the switch, so they can't land
        on a guessed pairing. Returns a short note to append to the reply
        ("" if nothing was held)."""
        log = self._session_log
        if log is None or not log.unassigned:
            return ""
        try:
            rifle = self.store.get_active_rifle()
            load_name = rifle.active_load_name
        except ValueError:
            return ""
        if load_name is None or load_name not in rifle.loads:
            return ""
        held, log.unassigned = log.unassigned, []
        for fps in held:
            log.readings.append({"rifle": rifle.name, "load": load_name, "fps": fps})
        log.last_activity = time.time()
        return f" Logged the {len(held)} held readings on the {load_name}."

    def _session_groups(self) -> list[tuple[str, str, list[float]]]:
        if self._session_log is None:
            return []
        return [(r, l, v) for (r, l), v in self._session_log.grouped().items()]

    def _session_summary(self, closing: bool = False) -> str:
        groups = self._session_groups()
        held = len(self._session_log.unassigned) if self._session_log else 0
        if not groups and not held:
            return "" if closing else "Nothing logged yet this session."
        multiple_rifles = len({g[0] for g in groups}) > 1
        total = sum(len(g[2]) for g in groups)
        parts = [f"{total} reading{'s' if total != 1 else ''} logged."]
        for rifle_name, load_name, fps in groups:
            avg = sum(fps) / len(fps)
            spread = max(fps) - min(fps) if len(fps) > 1 else 0.0
            label = self._short_load_label(rifle_name, load_name, multiple_rifles)
            parts.append(f"{len(fps)} on the {label}, average {avg:.0f}, spread {spread:.0f}.")
        if held:
            parts.append(f"{held} held readings not yet assigned to a load.")
        if any(len(g[2]) >= _MIN_READINGS_TO_SAVE for g in groups):
            parts.append("Say save velocities to store the averages.")
        return " ".join(parts)

    def end_session_summary(self) -> str:
        """Called by api.py when the frontend leaves Session Mode: turns
        the tracker off (no more observation tool) and returns a spoken
        recap -- "" if nothing was logged. The log itself is kept so the
        readings stay saveable afterward."""
        self._session_mode = False
        return self._session_summary(closing=True)

    def _request_save_session_velocities(self) -> str:
        eligible = []
        short = []
        for rifle_name, load_name, fps in self._session_groups():
            if len(fps) >= _MIN_READINGS_TO_SAVE:
                avg = sum(fps) / len(fps)
                spread = max(fps) - min(fps)
                eligible.append({"rifle": rifle_name, "load": load_name, "avg": avg, "n": len(fps), "spread": spread})
            else:
                short.append(f"{load_name} ({len(fps)})")
        if not eligible:
            if short:
                return (f"Need at least {_MIN_READINGS_TO_SAVE} readings on a load to save an average -- "
                        f"only have {', '.join(short)}.")
            return "Nothing logged to save yet."
        self._pending_session_save = eligible
        self._pending_session_save_at = time.time()
        multiple_rifles = len({e["rifle"] for e in eligible}) > 1
        listed = "; ".join(
            f"{self._short_load_label(e['rifle'], e['load'], multiple_rifles)} {e['avg']:.0f} over {e['n']} shots"
            for e in eligible
        )
        skipped = f" Skipping {', '.join(short)}, too few readings." if short else ""
        return f"Save these as the new velocities? {listed}.{skipped} Say yes to save."

    def _handle_session_save_confirm(self, text: str) -> str:
        low = text.lower().strip()
        entries = self._pending_session_save or []
        self._pending_session_save = None
        if not (_CONFIRM_YES_WORD_RE.match(low) or (
            re.search(r"\b(correct|right)\b", low) and not _NEGATED_CONFIRM_RE.search(low)
        )):
            return "Okay, not saving. The readings are still logged."
        saved, failed = [], []
        for e in entries:
            try:
                load = self.store.update_load_velocity(e["rifle"], e["load"], e["avg"])
            except (KeyError, ValueError):
                failed.append(e["load"])
                continue
            chrono_note = (f"Chrono-verified: {e['n']} shots, avg {e['avg']:.0f} fps, "
                           f"spread {e['spread']:.0f} fps.")
            load.notes = f"{load.notes} {chrono_note}".strip() if load.notes else chrono_note
            saved.append(e)
        self.store.save()
        # Saved pairings leave the log so they can't be saved twice.
        if self._session_log is not None and saved:
            done = {(e["rifle"], e["load"]) for e in saved}
            self._session_log.readings = [
                r for r in self._session_log.readings if (r["rifle"], r["load"]) not in done
            ]
        reply = "Saved. " + " ".join(f"{e['load']} is now {e['avg']:.0f} feet per second." for e in saved) if saved else ""
        if failed:
            reply = (reply + " " if reply else "") + f"Couldn't find {', '.join(failed)} anymore, so those weren't saved."
        return reply

    def _apply_conditions_update(
        self, temp_f: float | None = None, pressure_inhg: float | None = None,
        altitude_ft: float | None = None, humidity_pct: float | None = None,
    ) -> str:
        """Merges into the currently-set conditions rather than requiring
        every field restated -- "it's about 90 out" should work without
        also having to repeat pressure/altitude/humidity that haven't
        changed."""
        given = {"temp_f": temp_f, "pressure_inhg": pressure_inhg,
                 "altitude_ft": altitude_ft, "humidity_pct": humidity_pct}
        for name, value in given.items():
            if value is None:
                continue
            low, high, spoken = _CONDITION_BOUNDS[name]
            try:
                ok = low <= float(value) <= high
            except (TypeError, ValueError):
                ok = False
            if not ok:
                return f"{value} doesn't sound like {spoken}, so I left the conditions alone. Say it again?"
        self.atmosphere = AtmosphereConditions(
            temp_f=temp_f if temp_f is not None else self.atmosphere.temp_f,
            pressure_inhg=pressure_inhg if pressure_inhg is not None else self.atmosphere.pressure_inhg,
            altitude_ft=altitude_ft if altitude_ft is not None else self.atmosphere.altitude_ft,
            humidity_pct=humidity_pct if humidity_pct is not None else self.atmosphere.humidity_pct,
        )
        return (f"Conditions updated -- {self.atmosphere.temp_f:.0f} degrees, "
                f"{self.atmosphere.pressure_inhg:.2f} inches of mercury, "
                f"{self.atmosphere.humidity_pct:.0f} percent humidity, "
                f"{self.atmosphere.altitude_ft:.0f} feet.")

    # ------------------------------------------------------------------
    # Renaming rifles (Rick, 2026-11-16): "go through my existing rifles
    # once, suggest new names in that same style, and let me approve or
    # change each one. And add a voice command like 'rename this rifle'."
    # One rifle at a time, never a list. self._rename (JSON-safe, persisted):
    #   queue     names still to go, the current one first
    #   stage     "caliber" / "barrel" / "maker" (filling in what a name
    #             needs), "offer" (yes / own name / keep), "name" (asked for
    #             his own), "confirm" (his own name read back)
    #   skipped   what he said "skip" to for the current rifle
    #   maker, suggestion, custom   for the current rifle
    #   renamed   [old, new] pairs so far

    def _start_rename(self, names: list[str], custom: str = "") -> str:
        self._clear_pending_for_new_task()
        if not names:
            return "No rifles saved yet -- say 'new rifle' to set one up."
        rs = {"queue": list(names), "stage": None, "skipped": [], "maker": "", "suggestion": "",
              "custom": "", "renamed": [], "single": len(names) == 1, "at": time.time()}
        self._rename = rs
        if custom:
            rs["custom"] = custom
            rs["stage"] = "confirm"
            return f"Rename the {names[0]} to '{custom}' -- right?" + self._scheme_note(rs, custom)
        intro = "" if rs["single"] else f"Let's go through your {len(names)} rifles, one at a time. "
        return intro + self._rename_prompt(rs)

    def _request_named_rename(self, rest: str) -> str | None:
        """"rename my 6mm ARC to ARC 18 inch Bergara": which rifle, and the
        new name if one was said. Nothing is saved here -- the name is read
        back first. None when no saved rifle is meant (a load, say), so the
        turn carries on through the rest of handle()."""
        rest = rest.strip()
        help_m = _NAME_HELP_RE.search(rest)
        if help_m:
            rest = re.sub(r"[\s,;:-]*(?:\band\b|\bthen\b)?[\s,;:-]*$", "", rest[:help_m.start()]).strip()
        rest = re.sub(r"^(?:my|the)\s+", "", rest, flags=re.IGNORECASE)
        if re.fullmatch(r"(?:(?:a|one|one of (?:my|the)|any of (?:my|the))\s+)?rifles?", rest, re.IGNORECASE):
            return self._rename_from_parts("", "", bool(help_m))   # "rename rifle", "rename a rifle"
        if not rest or re.match(r"^(?:this|the|my|current|the current)?\s*rifles?\b", rest, re.IGNORECASE):
            return None   # _RENAME_ONE_RE / _RENAME_ALL_RE territory
        # "rename it 5.7x28 11.5 inch barrel" -- no "to", but "it" can't be
        # part of a rifle's name, so the rest is the new one (live, 2026-11-24:
        # it was matched against the saved names instead).
        it_m = re.match(r"^(?:it|this one)\s+(?!(?:to|as)\s)(.+)$", rest, re.IGNORECASE)
        if it_m:
            return self._rename_from_parts("", it_m.group(1), bool(help_m))
        # Each " to " / " as " is a possible split; the first whose left side
        # names exactly one rifle wins. With none, the whole thing may be
        # just the rifle ("rename the Tikka").
        splits = [(rest[:sm.start()], rest[sm.end():]) for sm in _RENAME_TO_RE.finditer(rest)]
        splits.append((rest, ""))
        ambiguous: list = []
        for old_q, new_q in splits:
            matches = self._rename_matches(old_q)
            if isinstance(matches, str):
                return matches
            if len(matches) == 1:
                return self._rename_from_parts(matches[0].name, new_q, bool(help_m))
            if len(matches) > 1 and not ambiguous:
                ambiguous = matches
        if ambiguous:
            return self._rename_which_one(ambiguous)
        if re.search(r"\b(?:loads?|ammo|bullets?)\b", rest, re.IGNORECASE) or not self.store.rifles:
            return None
        return f"I don't have a rifle called '{self._clean_rifle_query(splits[0][0])}'. Say rename and the rifle's name."

    @staticmethod
    def _clean_rifle_query(query: str) -> str:
        """'my six millimeter ARC rifle' -> '6mm ARC rifle' (the words speech
        to text writes out, as the saved names write them)."""
        q = re.sub(r"^(?:my|the)\s+", "", (query or "").strip(), flags=re.IGNORECASE)
        return _MILLIMETER_RE.sub(r"\1mm", _spoken_numbers(q)).strip(" .,!?")

    def _rename_matches(self, query: str) -> list | str:
        """The saved rifles a spoken rifle name could mean -- 'it' / 'this one'
        is the active rifle -- or what to say when there's no active one."""
        q = self._clean_rifle_query(query)
        if not q or re.fullmatch(r"(?:it|this(?: one| rifle)?|that(?: one| rifle)?|(?:the )?current(?: rifle)?)",
                                 q, re.IGNORECASE):
            try:
                return [self.store.get_active_rifle()]
            except ValueError:
                return "No rifle selected -- say which rifle to rename."
        return self.store.find_rifle_matches(q) or []

    @staticmethod
    def _rename_which_one(rifles: list) -> str:
        names = [r.name for r in rifles]
        listed = ", the ".join(names[:-1]) + f" or the {names[-1]}"
        return f"That could be the {listed}. Which one? Say rename and its full name."

    def _rename_from_parts(self, rifle_q: str, new_name: str, wants_help: bool = False) -> str:
        """Start renaming one rifle: read the new name back (nothing saved
        until a yes), or, with no name, offer one. Also what the model's
        rename_rifle tool comes through, for phrasings no pattern caught."""
        if not rifle_q.strip() and len(self.store.rifles) > 1 and not self.store.active_rifle_name:
            example = next(iter(self.store.rifles))
            return f"Which rifle? Say rename and its name -- like 'rename the {example} to' and the new name."
        if not self.store.rifles:
            return "No rifles saved yet -- say 'new rifle' to set one up."
        if rifle_q in self.store.rifles:
            matches = [self.store.rifles[rifle_q]]
        elif not rifle_q.strip() and len(self.store.rifles) == 1:
            matches = list(self.store.rifles.values())
        else:
            matches = self._rename_matches(rifle_q)
            if isinstance(matches, str):
                return matches
        if not matches:
            return f"I don't have a rifle called '{self._clean_rifle_query(rifle_q)}'. Say rename and the rifle's name."
        if len(matches) > 1:
            return self._rename_which_one(matches)
        rifle = matches[0]
        custom = _spoken_name(new_name) if new_name else ""
        if wants_help and not custom:
            self._start_rename([rifle.name])
            return self._rename_scheme_reply(self._rename)
        return self._start_rename([rifle.name], custom=custom)

    def _scheme_note(self, rs: dict, custom: str) -> str:
        """When his own name doesn't say the caliber: the caliber-barrel-maker
        name, offered once beside it."""
        if rs.get("suggestion") or mentions_caliber(custom):
            return ""
        rifle = self.store.rifles.get(rs["queue"][0])
        if rifle is None:
            return ""
        scheme = scheme_name(rifle, list(self.store.rifles.values()), maker_from_name(rifle.name))
        if not scheme or scheme.lower() == custom.lower():
            return ""
        rs["suggestion"] = scheme
        return f" Or, by caliber, barrel and maker: '{scheme}'."

    def _rename_scheme_reply(self, rs: dict) -> str:
        """He asked for a name: caliber, barrel length and maker, built from
        what the rifle has saved."""
        name = rs["queue"][0]
        rifle = self.store.rifles.get(name)
        maker = rs.get("maker") or maker_from_name(name)
        scheme = scheme_name(rifle, list(self.store.rifles.values()), maker) if rifle is not None else None
        if not scheme:
            rs["stage"] = "name"
            return ("A good scheme is caliber, barrel length and maker, like '6mm ARC 18-inch Bergara'. "
                    f"I don't have the {name}'s caliber saved -- what do you want to call it? Or say keep.")
        rs["suggestion"] = scheme
        rs["stage"] = "offer"
        tip = "" if maker else " Add the maker if you like."
        return (f"Caliber, barrel length and maker works well: how about '{scheme}'?{tip} "
                "Say yes, a different name, or keep.")

    def _rename_targets(self) -> list[str]:
        """Rifles whose name isn't already in the caliber-and-barrel style
        (or that are missing what such a name needs)."""
        rifles = list(self.store.rifles.values())
        out = []
        for r in rifles:
            if not r.caliber.strip():
                out.append(r.name)
                continue
            s = suggest_name(r.caliber, rifle_barrel(r), rifles,
                             maker=maker_from_name(r.name), exclude=r.name)
            if s is None or s.lower() != r.name.lower():
                out.append(r.name)
        return out

    def _rename_prompt(self, rs: dict, lead: str = "") -> str:
        """The question for the current rifle; moves past rifles that turn
        out to need nothing, and wraps up when the queue is empty."""
        while rs["queue"]:
            name = rs["queue"][0]
            r = self.store.rifles.get(name)
            if r is None:
                self._rename_next(rs)
                continue
            rifles = list(self.store.rifles.values())
            if not r.caliber.strip():
                if "caliber" in rs["skipped"]:
                    rs["stage"] = "name"
                    return f"{lead}What do you want to call the {name}? Or say keep."
                rs["stage"] = "caliber"
                return f"{lead}The {name}: what caliber is it? Or say skip."
            barrel = rifle_barrel(r)   # a length written in the old name counts
            if barrel is None and "barrel" not in rs["skipped"]:
                rs["stage"] = "barrel"
                return f"{lead}The {name}: what barrel length? Or say skip."
            if needs_maker(r.caliber, barrel, rifles, exclude=name) and not rs["maker"]:
                rs["maker"] = maker_from_name(name)
                if not rs["maker"] and "maker" not in rs["skipped"]:
                    rs["stage"] = "maker"
                    base = name_base(r.caliber, barrel)
                    return (f"{lead}The {name}: you have another {base}. "
                            f"What's the maker or action -- like Ruger or AR?")
            suggestion = suggest_name(r.caliber, barrel, rifles, maker=rs["maker"], exclude=name)
            if suggestion.lower() == name.lower():
                if rs["single"]:
                    rs["stage"] = "name"
                    return f"{lead}It's already called '{name}'. What do you want to call it?"
                self._rename_next(rs)
                continue
            rs["suggestion"] = suggestion
            rs["stage"] = "offer"
            return (f"{lead}The {name}: how about '{suggestion}'? "
                    f"Say yes, a different name, or keep.")
        return self._finish_rename(rs, lead)

    def _rename_next(self, rs: dict) -> None:
        rs["queue"].pop(0)
        rs.update(stage=None, skipped=[], maker="", suggestion="", custom="")

    def _finish_rename(self, rs: dict, lead: str = "") -> str:
        self._rename = None
        n = len(rs["renamed"])
        if rs["single"]:
            return lead.strip() or "Okay, name unchanged."
        done = f"Renamed {n} rifle{'s' if n != 1 else ''}." if n else "No names changed."
        return f"{lead}That's all of them. {done}"

    def _do_rename(self, rs: dict, new_name: str) -> str:
        old = rs["queue"][0]
        fields = {"name": new_name}
        rifle = self.store.rifles.get(old)
        if rifle is not None and rifle.barrel_length_in is None and rifle_barrel(rifle) is not None:
            fields["barrel_length_in"] = rifle_barrel(rifle)   # kept when the name that held it goes
        try:
            self.store.update_rifle_fields(old, **fields)
        except (ValueError, KeyError) as exc:
            rs["stage"] = "name"
            if "already exists" in str(exc):
                return f"There's already a rifle called '{new_name}'. What should I call the {old}?"
            return f"That didn't work -- {exc}. What should I call the {old}?"
        self.store.save()
        if self._session_log is not None:
            for reading in self._session_log.readings:
                if reading.get("rifle") == old:
                    reading["rifle"] = new_name
        rs["renamed"].append([old, new_name])
        self._rename_next(rs)
        return self._rename_prompt(rs, lead=f"Renamed to '{new_name}'. ")

    def _rename_question(self, rs: dict) -> str:
        """The question the rename is waiting on, asked again."""
        name, stage = rs["queue"][0], rs["stage"]
        if stage == "confirm":
            return f"Rename the {name} to '{rs['custom']}' -- right?"
        if stage == "offer":
            return f"The {name}: how about '{rs['suggestion']}'? Say yes, a different name, or keep."
        if stage == "name":
            return f"What should I call the {name}? Or say keep."
        return self._rename_prompt(rs)

    def _handle_rename_turn(self, text: str) -> str:
        rs = self._rename
        rs["at"] = time.time()
        low = text.lower().strip().strip(".!?")
        if _CANCEL_WORD_RE.match(low) or re.match(r"^(?:that'?s enough|done|i'?m done|that'?s all)\b", low):
            self._rename = None
            n = len(rs["renamed"])
            return "Okay, stopped." + (f" Renamed {n} rifle{'s' if n != 1 else ''}." if n else "")
        name = rs["queue"][0]
        keep = re.match(r"^(?:keep|skip|leave|next|pass|no change)\b|^no,? keep\b", low)
        stage = rs["stage"]
        if (stage in ("offer", "name", "confirm") and _NAME_HELP_RE.search(low)
                and not (stage == "confirm" and rs.get("suggestion") and _TAKE_SCHEME_RE.search(low))):
            return self._rename_scheme_reply(rs)
        # "Can you repeat that?" is never a name (2026-11-24, live: it was read
        # back as one, and the "Yes" that followed renamed the rifle to it).
        if _RENAME_REPEAT_RE.match(low):
            return self._rename_question(rs)
        if stage in ("offer", "name", "confirm") and _RENAME_QUESTION_RE.match(text.strip()):
            return f"Sorry -- what should I call the {name}? Or say keep."

        if stage in ("caliber", "barrel", "maker"):
            if _SKIP_RE.match(low):
                rs["skipped"].append(stage)
                return self._rename_prompt(rs)
            if stage == "caliber":
                fields = extract_setup_fields(text, "rifle", asking_about="caliber") or {}
                caliber = str(fields.get("caliber") or "").strip()
                if not caliber:
                    return f"Didn't catch the caliber. What caliber is the {name}? Or say skip."
                self.store.update_rifle_fields(name, caliber=caliber)
            elif stage == "barrel":
                m = re.search(r"\d+(?:\.\d+)?", _spoken_numbers(low))
                length = float(m.group()) if m else None
                if length is None or not 4 <= length <= 40:
                    return f"Didn't catch a barrel length. How long is the {name}'s barrel, in inches? Or say skip."
                self.store.update_rifle_fields(name, barrel_length_in=length)
            else:
                rs["maker"] = clean_maker(text)
                if not rs["maker"]:
                    return "Didn't catch that. What's the maker or action? Or say skip."
            self.store.save()
            return self._rename_prompt(rs)

        if stage == "confirm":
            if rs.get("suggestion") and (_TAKE_SCHEME_RE.search(low)
                                         or _spoken_name(text).lower() == rs["suggestion"].lower()):
                return self._do_rename(rs, rs["suggestion"])   # read out already, then chosen
            if _NAME_OFFER_YES_RE.match(low) and not _NEGATED_CONFIRM_RE.search(low):
                return self._do_rename(rs, rs["custom"])
            if keep:
                self._rename_next(rs)
                return self._rename_prompt(rs, lead="Okay, kept it. ")
            no_m = _CONFIRM_NO_RE.match(low)
            if no_m and not no_m.group(3).strip():
                rs["stage"] = "name"
                return f"Okay, what should I call the {name}? Or say keep."
            custom = _spoken_name(text)
            if not custom:
                return f"What should I call the {name}? Or say keep."
            rs["custom"] = custom
            return f"'{custom}' -- right?" + self._scheme_note(rs, custom)

        # "offer" or "name"
        if stage == "offer" and _NAME_OFFER_YES_RE.match(low) and not _NEGATED_CONFIRM_RE.search(low):
            return self._do_rename(rs, rs["suggestion"])
        if keep:
            self._rename_next(rs)
            return self._rename_prompt(rs, lead="Okay, kept it. ")
        no_m = _CONFIRM_NO_RE.match(low)
        if no_m and not no_m.group(3).strip():
            rs["stage"] = "name"
            return f"Okay, what should I call the {name}? Or say keep."
        custom = _spoken_name(text)
        if not custom or (stage == "name" and _NAME_OFFER_YES_RE.match(low)):
            return f"What should I call the {name}? Or say keep."
        rs["custom"] = custom
        rs["stage"] = "confirm"
        return f"'{custom}' -- right?" + self._scheme_note(rs, custom)

    def _clear_pending_for_new_task(self) -> None:
        """Drop every half-finished conversation (setup, calibration, the
        equipment check, and every yes/no or which-one question) -- a new
        top-level task was asked for."""
        self._setup = None
        self._calibration = None
        self._pending_delete = None
        self._pending_rifle_switch = None
        self._pending_load_switch = None
        self._pending_calibration_start = False
        self._pending_setup_kind = None
        self._pending_session_save = None
        self._equipment_check = None
        self._rename = None
        self._pending_true_velocity = None

    # ------------------------------------------------------------------
    # Equipment check (2026-11-16): "Ballistica, equipment check". A
    # preflight checklist, in order:
    #   1. through the camera phone: the framing (a sheet, its number, all
    #      four corner squares in view and clear of the edge, big enough,
    #      one sheet) and the sharpness -- and if the picture is soft,
    #      coaching the focus: turn the knob, say "check focus", hear
    #      "better", "softer" or "about the same";
    #   2. that the phone and the bench device are connected;
    #   3. which rifle, 4. which ammunition (both made the active ones);
    #   5. "All set", or what still needs fixing.
    # Problems are collected rather than stopping the check, so one pass
    # gives the whole list. The camera's view comes through rig.CameraLink
    # (self._camera): a few frames' result, never video.

    def _start_equipment_check(self) -> str:
        # issues: problems found along the way; framing_issues: what the
        # LATEST look through the camera found wrong with the framing (a
        # soft picture can hide a corner square, so a sharper look replaces
        # them).
        ec = {"step": None, "issues": [], "framing_issues": [], "link_note": "", "sharp_verdict": None,
              "focus_last": None, "focus_tries": 0, "asks": 0, "at": time.time()}
        parts = ["Equipment check."] + self._equipment_camera_check(ec)
        if ec["step"] == "focus":
            self._equipment_check = ec
            return " ".join(parts)
        return " ".join(parts + [p for p in (ec["link_note"], self._equipment_ask_rifle(ec)) if p])

    def _equipment_camera_check(self, ec: dict) -> list[str]:
        link = self._camera
        if link is None:
            ec["issues"].append("there's no camera link from here")
            return ["I can't reach a camera from here, so I'll skip the framing and focus."]
        status = link.status()
        if not status["connected"]:
            ec["issues"].append("the camera phone isn't connected: on the phone, open Range camera and tap Start camera")
            return ["I'm not hearing from the camera phone, so I can't check the framing or focus yet."]
        ec["link_note"] = ("The camera's running on this device." if status["same_device"]
                           else "Phone and tablet are connected.")
        result = link.look()
        if result is None:
            ec["issues"].append("the camera phone didn't send a picture")
            return ["The camera phone is checking in but didn't send me a picture in time."]
        return self._equipment_framing_report(ec, result)

    def _equipment_framing_report(self, ec: dict, r: dict) -> list[str]:
        issues = ec["framing_issues"] = []
        if not r.get("corners_found"):
            issues.append("the camera doesn't see a target sheet")
            return ["The camera doesn't see a target sheet. Aim it at a Ballistica sheet with all four black corner "
                    "squares in view."]
        number = r.get("sheet_number")
        sheet = f"sheet {number}" if number is not None else "a sheet with no number"
        missing = r.get("corners_missing") or []
        out = []
        if not missing:
            out.append(f"I see {sheet}, all four corners.")
        else:
            plural = len(missing) > 1
            out.append(f"I see {sheet}, but not the {_spoken_join(missing)} corner square{'s' if plural else ''}.")
            issues.append(f"the {_spoken_join(missing)} corner square{'s are' if plural else ' is'} out of view")
        if number is None:
            out.append("It has no number, so I can't tell it from other sheets -- print a numbered one.")
            issues.append("the sheet has no number")
        near = r.get("corners_near_edge") or []
        if near:
            squares = "corner squares are" if len(near) > 1 else "corner square is"
            out.append(f"The {_spoken_join(near)} {squares} right at the edge of the picture -- leave a little room.")
            issues.append(f"the {_spoken_join(near)} {squares} at the edge of the picture")
        if r.get("detail") == "too small":
            out.append("The sheet's small in the picture -- zoom in.")
            issues.append("the sheet is too small in the picture")
        if r.get("other_sheets"):
            out.append("Another sheet's in view too -- zoom so only one is.")
            issues.append("another sheet is in view")
        sharp = r.get("sharpness")
        if not sharp:
            out.append("I couldn't read the corner squares' edges well enough to judge the focus.")
            return out
        ec["sharp_verdict"] = sharp["verdict"]
        if sharp["verdict"] == "good":
            out.append("The picture's sharp.")
            return out
        ec["step"], ec["focus_last"], ec["focus_tries"] = "focus", sharp["blur_ratio"], 0
        out.append(f"The picture's {sharp['verdict']}. Let's fix the focus: turn the spotting scope's focus a little, "
                   "either way, then say check focus. Or say good enough to move on.")
        return out

    def _equipment_framing_issues_of(self, r: dict) -> list[str]:
        scratch = {"framing_issues": [], "issues": []}
        self._equipment_framing_report(scratch, r)
        return scratch["framing_issues"]

    def _handle_equipment_check_turn(self, text: str) -> str:
        ec = self._equipment_check
        low = text.lower().strip()
        if _EQUIPMENT_STOP_RE.search(low):
            self._equipment_check = None
            return "Okay, stopped the equipment check."
        if ec["step"] == "focus":
            return self._equipment_focus_turn(ec, low)
        if ec["step"] == "rifle":
            return self._equipment_rifle_turn(ec, text)
        if ec["step"] == "load":
            return self._equipment_load_turn(ec, text)
        self._equipment_check = None
        return "Equipment check's done."

    def _equipment_focus_turn(self, ec: dict, low: str) -> str:
        if _FOCUS_SKIP_RE.search(low):
            if ec["sharp_verdict"] != "good":
                ec["issues"].append(f"the picture is still {ec['sharp_verdict']}")
            return self._equipment_after_focus(ec, "Okay, leaving the focus there.")
        link = self._camera
        if link is None or not link.status()["connected"]:
            ec["issues"].append("the camera phone dropped out during the focus check")
            return self._equipment_after_focus(ec, "I've lost the camera phone, so I'll leave the focus.")
        ec["focus_tries"] += 1
        result = link.look()
        sharp = (result or {}).get("sharpness")
        if not sharp:
            if ec["focus_tries"] >= _FOCUS_MAX_TRIES:
                ec["issues"].append("I couldn't judge the focus")
                return self._equipment_after_focus(ec, "I still can't get a clear look, so I'll leave the focus.")
            return ("I didn't get a clear look at the corner squares. Check the sheet's in view, then say check "
                    "focus -- or good enough to move on.")
        ratio, verdict = sharp["blur_ratio"], sharp["verdict"]
        change = ratio - ec["focus_last"]
        ec["focus_last"], ec["sharp_verdict"] = ratio, verdict
        if verdict == "good":
            # The framing as this sharper look sees it (blur can hide a corner square).
            ec["framing_issues"] = self._equipment_framing_issues_of(result)
            still = ec["framing_issues"]
            return self._equipment_after_focus(
                ec, "That's sharp now." + (f" But {_spoken_join(still)}." if still else ""))
        if ec["focus_tries"] >= _FOCUS_MAX_TRIES:
            ec["issues"].append(f"the picture is still {verdict}")
            return self._equipment_after_focus(ec, f"Still {verdict}, but I'll leave it there for now.")
        if change < -_FOCUS_CHANGE:
            return ("Better" + (", close now" if verdict == "a little soft" else "") +
                    ". Keep turning the same way, a little more, then say check focus.")
        if change > _FOCUS_CHANGE:
            return "That's softer. Turn it back the other way, past where you started, then say check focus."
        return "About the same. Turn it a bit further, then say check focus."

    def _equipment_after_focus(self, ec: dict, said: str) -> str:
        ec["step"] = None
        return " ".join(p for p in (said, ec["link_note"], self._equipment_ask_rifle(ec)) if p)

    def _equipment_choose(self, names: list[str], text: str) -> str | None:
        """_resolve_pending_choice, plus one more try for a name word that
        speech-to-text split in two ("the hand load" for "Handload ..."): a
        name word of 5+ letters found in the answer with its spaces taken
        out, when exactly one name has such a word."""
        chosen = self._resolve_pending_choice(names, text)
        if chosen is not None:
            return chosen
        squashed = re.sub(r"[^a-z0-9]", "", text.lower())
        hits = [n for n in names
                if any(len(w) >= 5 and not any(ch.isdigit() for ch in w) and w in squashed
                       for w in re.findall(r"[a-z0-9]+", n.lower()))]
        return hits[0] if len(hits) == 1 else None

    # Which rifle (Rick, 2026-11-16): never a list of every rifle. "What
    # caliber are you shooting?", then "What barrel length?" if more than one
    # fits, then "The 6.5 Creedmoor Tikka, 24-inch barrel -- right?". Naming
    # the rifle itself ("the Tikka") skips straight to it. ec["pick"] holds
    # the rifles still in the running and what was just asked.
    def _equipment_ask_rifle(self, ec: dict) -> str:
        names = list(self.store.rifles.keys())
        if not names:
            ec["issues"].append("no rifle is saved yet: say new rifle to add one")
            return self._equipment_finish(ec)
        ec["step"], ec["asks"] = "rifle", 0
        self._equipment_check = ec
        if len(names) == 1:
            ec["pick"] = {"cands": names, "asking": "confirm"}
            return confirm_question(self.store.rifles[names[0]])
        ec["pick"] = {"cands": names, "asking": "caliber"}
        return "What caliber are you shooting?"

    def _equipment_rifle_turn(self, ec: dict, text: str) -> str:
        pick = ec.get("pick") or {"cands": list(self.store.rifles.keys()), "asking": "caliber"}
        every = list(self.store.rifles.values())
        cands = [self.store.rifles[n] for n in pick["cands"] if n in self.store.rifles] or every
        low = text.lower().strip()
        if pick["asking"] == "confirm":
            if _CONFIRM_YES_WORD_RE.match(low) or _RIGHT_YES_RE.match(low):
                return self._equipment_rifle_chosen(ec, cands[0].name)
            no = _CONFIRM_NO_RE.match(low)
            if no and not no.group(3).strip():
                ec["pick"] = {"cands": [r.name for r in every], "asking": "caliber"}
                return "Okay. What caliber are you shooting?"
            if no:
                text = no.group(3)
            cands = every                                   # a fresh answer: start from every rifle
        names = [r.name for r in cands]
        narrowed, heard = narrow_rifles(cands, text, expect_barrel=pick["asking"] == "barrel")
        # Named outright ("the Tikka"): no need to confirm what he just said.
        # ("The second one" only means something after a list was read.)
        by_name = (None if pick["asking"] != "name" and _has_ordinal(text)
                   else self._equipment_choose(names, text))
        if by_name is not None and (not heard or [r.name for r in distinct_name_hits(cands, text)] == [by_name]):
            return self._equipment_rifle_chosen(ec, by_name)
        if heard and len(narrowed) == 1:
            ec["pick"] = {"cands": [narrowed[0].name], "asking": "confirm"}
            return confirm_question(narrowed[0])
        if heard and narrowed and len(narrowed) < len(cands):
            question, asking = next_rifle_question(narrowed, asked_caliber=True)
            ec["pick"] = {"cands": [r.name for r in narrowed], "asking": asking}
            return question
        ec["asks"] += 1
        if ec["asks"] >= 2:
            ec["issues"].append("I didn't get which rifle")
            return self._equipment_finish(ec)
        if heard and not narrowed:
            if pick["asking"] == "barrel":
                return "None of them has that barrel length. What barrel length?"
            ec["pick"] = {"cands": [r.name for r in every], "asking": "caliber"}
            return "I don't have a rifle saved in that caliber. What caliber are you shooting?"
        question, asking = (("What caliber are you shooting?", "caliber") if len(cands) == len(every)
                            else next_rifle_question(cands, asked_caliber=True))
        ec["pick"] = {"cands": names, "asking": asking}
        return f"Didn't catch which rifle. {question}"

    def _equipment_rifle_chosen(self, ec: dict, chosen: str) -> str:
        ec.pop("pick", None)
        if self.store.active_rifle_name != chosen:
            self.store.active_rifle_name = chosen
            self.store.save()
            self._forget_chat_history()
        self._share_into(self.store.rifles[chosen])
        return f"The {chosen}. " + self._equipment_ask_load(ec)

    def _equipment_ask_load(self, ec: dict) -> str:
        rifle = self.store.get_active_rifle()
        names = list(rifle.loads.keys())
        if not names:
            ec["issues"].append(f"no ammunition is saved for the {rifle.name}: say new load to add it")
            return self._equipment_finish(ec)
        ec["step"], ec["asks"] = "load", 0
        ec["load_cands"] = names
        listed = short_list(names)
        if listed:
            return f"And which ammunition -- {listed}?"
        return f"And which ammunition? {which_load_question(list(rifle.loads.values()), rifle.name)}"

    def _equipment_load_turn(self, ec: dict, text: str) -> str:
        rifle = self.store.get_active_rifle()
        names = [n for n in ec.get("load_cands") or [] if n in rifle.loads] or list(rifle.loads.keys())
        listed = short_list(names)
        chosen = (None if not listed and _has_ordinal(text) else self._equipment_choose(names, text))
        if chosen is None:
            fits, heard = narrow_loads([rifle.loads[n] for n in names], text)
            if heard and len(fits) == 1:
                chosen = fits[0].name
            elif heard and 1 < len(fits) < len(names):
                ec["load_cands"] = [ld.name for ld in fits]
                return which_load_question(fits, rifle.name)
        if chosen is None:
            ec["asks"] += 1
            if ec["asks"] >= 2:
                ec["issues"].append("I didn't get which ammunition")
                return self._equipment_finish(ec)
            if listed:
                return f"Didn't catch which ammunition -- {listed}?"
            return f"Didn't catch which ammunition. {which_load_question([rifle.loads[n] for n in names], rifle.name)}"
        if rifle.active_load_name != chosen:
            rifle.active_load_name = chosen
            self.store.save()
            self._forget_chat_history()
        estimate = (f" {rifle.loads[chosen].muzzle_velocity_fps:.0f} feet per second is an estimate -- "
                    f"chrono it, or tell me where your hits landed." if is_estimate(rifle.loads[chosen]) else "")
        return f"The {chosen}.{estimate} " + self._equipment_finish(ec)

    def _equipment_finish(self, ec: dict) -> str:
        self._equipment_check = None
        issues = ec["framing_issues"] + ec["issues"]
        if not issues:
            return "All set."
        return f"Still needs fixing: {_spoken_join(issues)}."

    def _status(self) -> str:
        try:
            solver, rifle, load = self.solver()
        except ValueError as exc:
            return str(exc)
        # Range retest, 2026-09-06: "what rifle/load are we using" was read
        # back at full conversational speed -- fine for small talk, too
        # fast to follow for a dense rifle/load/conditions dump. Same
        # readout pace as a drop-at-range solution, not a general-chat one.
        self._last_reply_is_readout = True
        return (
            f"Rifle: {rifle.name} (scope height {rifle.scope_height_in}in, "
            f"click value {rifle.click_value_mrad} mrad)\n"
            f"Load: {load.name} -- {load.bullet_weight_gr}gr, BC {load.bc} {load.drag_model}, "
            f"{load.muzzle_velocity_fps:.0f} fps{' (estimated)' if is_estimate(load) else ''}, "
            f"zero {load.zero_distance_yd}yd\n"
            f"Conditions: {self.atmosphere.temp_f:.0f}F, {self.atmosphere.pressure_inhg:.2f}inHg, "
            f"{self.atmosphere.humidity_pct:.0f}% RH, {self.atmosphere.altitude_ft:.0f}ft\n"
            f"Wind: {self.wind.speed_mph:.0f} mph @ {self.wind.clock_deg / 30:g} o'clock"
        )

    def _wind_status(self) -> str:
        """Wind alone, not the full rifle/load/conditions dump -- real
        feedback (2026-09-18): "status" is genuinely useful once, at the
        start of a session, but reading the whole rifle and load back
        every time is exactly the wrong amount of information when all
        that's actually being checked mid-string is the wind. Same
        one-line wind format "status" already uses, just without
        everything ahead of it."""
        self._last_reply_is_readout = True
        return f"Wind: {self.wind.speed_mph:.0f} mph @ {self.wind.clock_deg / 30:g} o'clock"

    def _drop_at(self, range_yd: float) -> str:
        # "Solution, 0 yards. Elevation, up 0.0 mils" (real range test,
        # 2026-09-23, from a "1,000" the comma-splitter turned into 0) read
        # back as if it were an answer. No real request is for zero yards;
        # a solution that looks valid but isn't is the worst kind of reply.
        if range_yd <= 0:
            return "I didn't catch a distance -- say it again."
        solver, rifle, load = self.solver()
        point = solver.at_range(load.zero_distance_yd, range_yd)
        r = report_for_point(point, rifle.click_value_mrad)

        # Speak in whatever unit the rifle's own turrets/reticle actually
        # use -- not inches, not clicks, not "give three numbers and let
        # the shooter do the conversion in their head at the line." Rick's
        # feedback after the first live wake-word test: too much at once,
        # wrong units for what he actually dials.
        if rifle.reticle_unit == "MOA":
            elev_val, wind_val, unit_word = r.drop_moa, r.windage_moa, "M O A"
        else:
            elev_val, wind_val, unit_word = r.drop_mrad, r.windage_mrad, "mils"

        elev_dir = "up" if elev_val >= 0 else "down"
        wind_dir = "left" if wind_val >= 0 else "right"

        # Remembered so "repeat windage/elevation/solution" can re-speak
        # this without recalculating -- see _repeat().
        self._last_solution = {
            "range_yd": r.range_yd, "elev_dir": elev_dir, "elev_val": abs(elev_val),
            "wind_dir": wind_dir, "wind_val": abs(wind_val), "unit_word": unit_word,
        }

        # Two full sentences, not one comma-separated run-on: the period
        # gives TTS a natural pause between elevation and windage instead
        # of both numbers running together.
        self._last_reply_is_readout = True
        # A supersonic load near or past where it goes subsonic gets one
        # heads-up after the numbers (Rick, 2026-11-28): where it crosses
        # today, and the yardages it's likely to be less stable over --
        # where a G1/G7 prediction also holds up least well. It replaced a
        # bare "past supersonic range, treat that as approximate", which
        # only came once the target was already past it. Loads that are
        # subsonic from the muzzle (pistol, 300 Blackout subs) never get it.
        caution = ""
        muzzle_mach = load.muzzle_velocity_fps / solver.atmosphere.speed_of_sound_fps()
        if muzzle_mach > _SUPERSONIC_LOAD_MACH:
            warning = transonic_warning(solver, load.zero_distance_yd, range_yd, point.mach)
            if warning:
                caution = " " + warning
        if is_estimate(load):
            caution += " Speed is an estimate."
        return (f"Solution, {r.range_yd:.0f} yards. "
                f"Elevation, {elev_dir} {abs(elev_val):.1f} {unit_word}. "
                f"Windage, {wind_dir} {abs(wind_val):.1f} {unit_word}.{caution}")

    def _energy_at(self, range_yd: float) -> str:
        """Only when asked (Rick, 2026-11-28): the spoken firing solution
        stays elevation and windage. 0 yards is the muzzle."""
        if range_yd < 0:
            return "I didn't catch a distance -- say it again."
        solver, rifle, load = self.solver()
        if not load.bullet_weight_gr or load.bullet_weight_gr <= 0:
            return (f"I don't have a bullet weight for the {load.name}, so I can't work out "
                    f"its energy. What does the bullet weigh, in grains?")
        point = solver.at_range(load.zero_distance_yd, range_yd)
        energy = energy_ft_lb(load.bullet_weight_gr, point.velocity_fps)
        self._last_reply_is_readout = True
        where = "At the muzzle" if range_yd == 0 else f"At {range_yd:.0f} yards"
        estimate = " Speed is an estimate." if is_estimate(load) else ""
        return (f"{where}, {energy:,.0f} foot-pounds, "
                f"{point.velocity_fps:,.0f} feet per second.{estimate}")

    def _repeat(self, part: str) -> str:
        s = self._last_solution
        if s is None:
            return "No solution given yet -- ask for a range first."
        self._last_reply_is_readout = True
        if part == "elevation":
            return f"Elevation, {s['elev_dir']} {s['elev_val']:.1f} {s['unit_word']}."
        if part == "windage":
            return f"Windage, {s['wind_dir']} {s['wind_val']:.1f} {s['unit_word']}."
        return (f"Solution, {s['range_yd']:.0f} yards. "
                f"Elevation, {s['elev_dir']} {s['elev_val']:.1f} {s['unit_word']}. "
                f"Windage, {s['wind_dir']} {s['wind_val']:.1f} {s['unit_word']}.")

    def _table(self, max_range_yd: float, step_yd: float) -> str:
        solver, rifle, load = self.solver()
        points = solver.drop_table(load.zero_distance_yd, max_range_yd, step_yd)
        reports = report_table(points, rifle.click_value_mrad)
        self._last_reply_is_readout = True
        return format_table_text(reports, load.bullet_weight_gr)

    def _minimum_spread_zero(self, max_range_yd: float) -> str:
        solver, rifle, load = self.solver()
        result = find_minimum_spread_zero(solver, max_range_yd)
        self._last_reply_is_readout = True
        return (f"Your {result.zero_distance_yd:.0f} yard zero minimizes spread out to "
                f"{max_range_yd:.0f} yards -- peak rise {result.max_height_in:.1f} inches, "
                f"terminal drop {result.min_height_in:.1f} inches, "
                f"total spread {result.spread_in:.1f} inches.")

    def _solve_angle(self, observed_clicks: float, los_yd: float, ref_yd: float) -> str:
        solver, rifle, load = self.solver()
        try:
            result = solve_incline_angle(
                solver, load.zero_distance_yd, ref_yd, los_yd,
                observed_clicks, rifle.click_value_mrad,
            )
        except ValueError as exc:
            return str(exc)
        holdover = result.corrected_holdover_clicks(solver, load.zero_distance_yd, los_yd, rifle.click_value_mrad)
        self._last_reply_is_readout = True
        return (f"Angle confirmed, {result.angle_deg:.1f} degrees. "
                f"Shoot-to distance {result.shoot_to_distance_yd:.0f} yards. "
                f"Corrected holdover {holdover:.1f} clicks. Solution locked.")


def main() -> None:
    store = ProfileStore()
    if not store.rifles:
        bootstrap_default_profile(store)
        print("No profiles found -- loaded the AR-15 20in Faxon / 77gr SMK test case.")

    cli = BallisticaCLI(store)
    print("Ballistica. Type 'help' for commands, 'quit' to exit.")
    while True:
        try:
            line = input("> ")
        except (EOFError, KeyboardInterrupt):
            break
        try:
            reply = cli.handle(line)
        except SystemExit:
            break
        if reply:
            print(reply)


if __name__ == "__main__":
    sys.exit(main() or 0)
