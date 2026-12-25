"""Which language is being spoken or written.

Typed text gets its language from its script. Speech gets it from the language-ID
model, through ``LanguageTracker``, which decides the caller's language once and
keeps it for the call instead of re-guessing every turn.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

# Languages the app offers, by the codes Whisper and the language-ID model use.
LANGUAGE_NAMES = {
    "en": "English", "hi": "Hindi", "te": "Telugu", "ta": "Tamil", "kn": "Kannada", "ml": "Malayalam",
    "bn": "Bengali", "mr": "Marathi", "gu": "Gujarati", "pa": "Punjabi", "ur": "Urdu", "or": "Odia",
    "as": "Assamese",
}

# Unicode block start, end, language. Devanagari is read as Hindi (Marathi uses it too).
_SCRIPTS = [
    (0x0C00, 0x0C7F, "te"),
    (0x0B80, 0x0BFF, "ta"),
    (0x0C80, 0x0CFF, "kn"),
    (0x0D00, 0x0D7F, "ml"),
    (0x0980, 0x09FF, "bn"),
    (0x0A80, 0x0AFF, "gu"),
    (0x0A00, 0x0A7F, "pa"),
    (0x0B00, 0x0B7F, "or"),
    (0x0900, 0x097F, "hi"),
    (0x0600, 0x06FF, "ur"),
]


def script_of(ch: str) -> str | None:
    """The language a character's script belongs to ("en" for Latin letters), or
    None for digits, spaces and punctuation, which belong to any script."""
    code = ord(ch)
    for start, end, lang in _SCRIPTS:
        if start <= code <= end:
            return lang
    if ch.isascii() and ch.isalpha() or 0x00C0 <= code <= 0x024F:
        return "en"
    return None


def guess_language(text: str, default: str = "en") -> str:
    counts: dict[str, int] = {}
    for ch in text:
        lang = script_of(ch)
        if lang and lang != "en":
            counts[lang] = counts.get(lang, 0) + 1
    return max(counts, key=counts.__getitem__) if counts else default


def written_in_latin(lang: str) -> bool:
    """Whether ``lang`` is written in Latin letters (English, and languages without an
    Indian script here)."""
    return lang == "en" or lang not in LANGUAGE_NAMES


def needs_translation(text: str, lang: str) -> bool:
    """Whether English-looking ``text`` should be translated before it is said to a
    caller speaking ``lang``: it has no letters of any Indian script, and ``lang``
    isn't written in Latin letters."""
    return lang != "en" and lang in LANGUAGE_NAMES and not any(
        (script_of(ch) or "en") != "en" for ch in text)


# Words written with a full stop that doesn't end the sentence ("Dr. Rao", "Road
# No. 12"). "No." is the word "no" unless a number follows it.
ABBREVIATIONS = frozenset({
    "no", "nos", "mr", "mrs", "ms", "dr", "st", "rd", "sr", "jr", "opp", "apt", "approx", "nr", "ph", "tel",
    "vs", "prof", "sh", "smt", "ave", "blvd", "bldg", "dept", "govt", "pvt", "ltd",
})
_BEFORE_NUMBERS = frozenset({"no", "nos"})
_LAST_WORD = re.compile(r"(?:^|[^\w.])([A-Za-z]+)$")


def full_stop_ends_sentence(before: str, after: str | None) -> bool | None:
    """Whether a full stop between ``before`` and ``after`` ends a sentence, or None
    when that depends on what follows and ``after`` isn't known yet (the text is
    still arriving)."""
    m = _LAST_WORD.search(before)
    word = m.group(1).lower() if m else ""
    if word not in ABBREVIATIONS:
        return True
    if word in _BEFORE_NUMBERS:
        rest = (after or "").lstrip()
        if not rest:
            return None if after is None else True
        return not (rest[0].isdigit() or rest[0] == "#")
    return False


def script_runs(text: str) -> list[tuple[str, str]]:
    """Splits text into (language, piece) runs of one script each. Digits, spaces and
    punctuation stay with the run they are in (or start the text's first run)."""
    runs: list[list[str]] = []
    for ch in text:
        lang = script_of(ch)
        if not runs:
            runs.append([lang or "", ch])
        elif lang is None or lang == runs[-1][0] or not runs[-1][0]:
            if lang and not runs[-1][0]:
                runs[-1][0] = lang
            runs[-1][1] += ch
        else:
            runs.append([lang, ch])
    return [(lang or "en", piece) for lang, piece in runs]


# The language-ID model tells some languages apart more by their words than by how
# they sound: spoken Hindi is often scored as Urdu. Unless both are caller languages,
# a score for one counts for the other.
SOUNDS_ALIKE = {"hi": ("ur",), "ur": ("hi",)}


@dataclass
class Heard:
    """What the tracker made of one utterance."""

    language: str
    confidence: float
    changed: bool  # the call's language is now different (or was decided for the first time)


class LanguageTracker:
    """The language one caller speaks, decided once and then kept for the call.

    Each utterance's language-ID log-probabilities are restricted to the languages
    the user's callers speak (``candidates``, most likely first; that order is a
    small prior). Until the language is settled, the evidence of all the call's
    utterances so far is added up, longer ones counting for more, and the language
    is settled once it is clear. After that one odd-sounding turn changes nothing: the
    language changes only after ``switch_after`` turns in a row that are clearly in the
    same other language. A short "hello" or "haan" is too little to go on and never
    changes a settled language.
    """

    def __init__(self, candidates: list[str], *, prior_step: float = 0.1, settle_at: float = 0.95,
                 settle_seconds: float = 4.0, switch_at: float = 0.9, switch_after: int = 2,
                 min_seconds: float = 1.5, full_weight_seconds: float = 4.0):
        self.candidates = list(dict.fromkeys(c for c in candidates if c)) or ["en"]
        self.prior_step = prior_step
        self.prior = {lang: -prior_step * i for i, lang in enumerate(self.candidates)}
        self.settle_at, self.settle_seconds = settle_at, settle_seconds
        self.switch_at, self.switch_after = switch_at, switch_after
        self.min_seconds, self.full_weight_seconds = min_seconds, full_weight_seconds
        self.language = self.candidates[0]
        self.confidence = 0.0
        self.settled = False
        self.decided = False  # whether anything has been heard or chosen yet
        self._evidence = {lang: 0.0 for lang in self.candidates}
        self._seconds = 0.0
        self._challenger: str | None = None
        self._challenges = 0

    def _scores(self, logprobs: dict[str, float]) -> dict[str, float]:
        scores = {}
        for lang in self.candidates:
            alike = [a for a in SOUNDS_ALIKE.get(lang, ()) if a not in self.candidates]
            parts = [logprobs[x] for x in (lang, *alike) if x in logprobs]
            top = max(parts, default=-1e9)
            scores[lang] = top + math.log(sum(math.exp(x - top) for x in parts)) if parts else -1e9
        return scores

    def restrict(self, logprobs: dict[str, float]) -> dict[str, float]:
        """Probabilities over the candidates only (they sum to 1)."""
        scores = self._scores(logprobs)
        top = max(scores.values())
        exp = {lang: math.exp(s - top) for lang, s in scores.items()}
        total = sum(exp.values())
        return {lang: v / total for lang, v in exp.items()}

    def _posterior(self) -> dict[str, float]:
        return self.restrict({lang: self._evidence[lang] + self.prior[lang] for lang in self.candidates})

    def hear(self, logprobs: dict[str, float], seconds: float) -> Heard:
        """One utterance's language-ID result (log-probabilities by language)."""
        before = self.language, self.decided
        post = self.restrict(logprobs)
        if not self.settled:
            weight = min(1.0, seconds / self.full_weight_seconds)
            for lang, p in post.items():
                self._evidence[lang] += weight * math.log(max(p, 1e-9))
            self._seconds += seconds
            overall = self._posterior()
            self.language = max(overall, key=overall.__getitem__)
            self.confidence = overall[self.language]
            if self.confidence >= self.settle_at and self._seconds >= self.settle_seconds:
                self.settled = True
        elif seconds >= self.min_seconds:
            top = max(post, key=post.__getitem__)
            if top != self.language and post[top] >= self.switch_at:
                self._challenges = self._challenges + 1 if top == self._challenger else 1
                self._challenger = top
                if self._challenges >= self.switch_after:
                    self._switch(top, post[top])
            else:
                self._challenger, self._challenges = None, 0
                if top == self.language:
                    self.confidence = max(self.confidence, post[top])
        self.decided = True
        return Heard(self.language, self.confidence, (self.language, True) != before)

    def choose(self, language: str, confidence: float = 1.0) -> Heard:
        """The language is known for sure (chosen in the app, or the caller typed in
        that script): it is settled at once."""
        before = self.language, self.decided
        if language not in self.candidates:
            self.candidates.append(language)
            self.prior[language] = min(self.prior.values()) - self.prior_step
            self._evidence[language] = 0.0
        self._switch(language, confidence)
        self.decided = True
        return Heard(self.language, self.confidence, (self.language, True) != before)

    def _switch(self, language: str, confidence: float) -> None:
        self.language, self.confidence, self.settled = language, confidence, True
        self._challenger, self._challenges = None, 0


# Spoken clock times with a half or quarter ("साढ़े आठ", "ఎనిమిదిన్నర", "எட்டரை"):
# the translation model turns them into the wrong hour ("8 PM" for half past eight),
# so they are written as digits before the caller's words are translated.
_HOURS = {
    "hi": ["एक", "दो", "तीन", "चार", "पाँच|पांच", "छह|छः|छे", "सात", "आठ", "नौ", "दस", "ग्यारह", "बारह"],
    "te": ["ఒంటి|ఒకటి", "రెండు", "మూడు", "నాలుగు", "ఐదు", "ఆరు", "ఏడు", "ఎనిమిది", "తొమ్మిది", "పది",
           "పదకొండు", "పన్నెండు"],
    "ta": ["ஒன்ற", "இரண்ட", "மூன்ற", "நால|நான்க", "ஐந்த", "ஆற", "ஏழ", "எட்ட", "ஒன்பத", "பத்த",
           "பதினொன்ற", "பன்னிரண்ட"],
}
_HI_HALF = "साढ़े|साढे|साड़े|साडे"
_HI_END = r"(?![\u0900-\u097F])"  # the number word ends here (\b fails after a vowel sign)
_HI_NOT_TIME = (r"(?!\s*(?:सौ|हज़ार|हजार|लाख|करोड़|किलो|ग्राम|लीटर|रुपये|रुपए|घंटे|घंटा|घंटों|दिन|साल|महीने|"
                r"हफ़्ते|हफ्ते|फ़ीट|फीट|मीटर|प्रतिशत|परसेंट|लोग|लोगों))")


def clock_times_as_digits(text: str, lang: str) -> str:
    """``text`` with spoken half and quarter hours in ``lang`` written as "8:30"."""
    hours = _HOURS.get(lang)
    if not hours:
        return text
    if lang == "hi":
        # ढ़ comes as one character (U+095D) or as ढ plus a dot (U+0922 U+093C); NFC
        # keeps both as they are, so both sides are compared decomposed.
        text = unicodedata.normalize("NFD", text)

        def sub(pattern: str, repl: str, s: str) -> str:
            return re.sub(unicodedata.normalize("NFD", pattern), repl, s)
    else:
        sub = re.sub
    for n, words in enumerate(hours, start=1):
        if lang == "hi":
            w = rf"(?:{words}){_HI_END}"
            text = sub(rf"(?:{_HI_HALF})\s+{w}{_HI_NOT_TIME}", f"{n}:30", text)
            # Speech recognition often writes साढ़े as सारे ("all"): only before बजे.
            text = sub(rf"सारे\s+{w}(?=\s*बजे)", f"{n}:30", text)
            text = sub(rf"सवा\s+{w}{_HI_NOT_TIME}", f"{n}:15", text)
            text = sub(rf"पौने\s+{w}{_HI_NOT_TIME}", f"{(n - 2) % 12 + 1}:45", text)
        elif lang == "te":
            # ఎనిమిది + అర = ఎనిమిదిన్నర; the last vowel sign of the number merges.
            stems = "|".join(w[:-1] if w[-1] in "ుిఁ" else w for w in words.split("|"))
            # ...also when speech recognition splits it ("ఎనిమిది నరకు").
            # Only as a time: "...న్నరకు" (at), "...న్నర గంటలకు"; "ఒకటిన్నర లక్షలు" is a sum.
            text = re.sub(rf"(?:{stems})[ుి]?(?:న్నర|\s+న?నర)(?=క[ుి]|\s*గంట)", f"{n}:30", text)
        else:
            # Only as a time: "எட்டரை மணிக்கு", "எட்டரைக்கு"; "ஒன்றரை லட்சம்" is a sum.
            text = re.sub(rf"(?:{words})ரை(?=க்கு|\s*மணி)", f"{n}:30", text)
    if lang == "hi":
        text = sub(r"(?:डेढ़|डेढ)\s+बजे", "1:30 बजे", text)
        text = sub(r"ढाई\s+बजे", "2:30 बजे", text)
        text = unicodedata.normalize("NFC", text)
    # "8:30కు" -> "8:30 కు": the suffix stays a word of its own.
    return re.sub(r"(\d:\d\d)(?=[\u0C00-\u0C7F\u0B80-\u0BFF])", r"\1 ", text)


# IndicTrans2 reads "8:30" as "1: 30" (seen in Telugu, Hindi and Tamil), but "8.30"
# right; its English then says "8: 30".
_CLOCK = re.compile(r"(?<![\d.:])([01]?\d|2[0-3]):([0-5]\d)(?![\d.:])")


def times_for_translation(text: str) -> tuple[str, list[str]]:
    """``text`` with every clock time ("8:30") written "8.30", and the times, to put
    back in the translation with ``times_from_translation``."""
    times: list[str] = []

    def dot(m: re.Match) -> str:
        times.append(f"{int(m.group(1))}:{m.group(2)}")
        return f"{int(m.group(1))}.{m.group(2)}"
    return _CLOCK.sub(dot, text), times


def times_from_translation(text: str, times: list[str]) -> str:
    for t in dict.fromkeys(times):
        h, mm = t.split(":")
        text = re.sub(rf"(?<![\d.:]){h}\s*[.:]\s*{mm}(?!\d|[.:]\d)", t, text)
    return text
