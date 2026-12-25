"""The conversation brain, independent of audio.

``Conversation`` turns what the other party said into a stream of actions
(say this sentence, put the call on hold, end the call, ...). The audio layer in
``session.py`` executes them. Keeping this text-only makes the call logic easy
to test without any speech models.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field

from . import prompts
from .guardrails import detect_sensitive_request, published_numbers, scrub_outgoing
from .languages import full_stop_ends_sentence
from .models import Profile, Task
from .phrases import fill, phrase
from .providers.llm import LLM, Message
from .screening import classify_utterance

log = logging.getLogger("opencall.agent")

# ---------------------------------------------------------------- actions
@dataclass
class Say:
    """Words for the other party. ``fixed`` names a fixed line (see phrases.py): ``text``
    is then its English, and the call says it in the caller's language from the
    hand-written or cached translation."""

    text: str
    fixed: str = ""


@dataclass
class Hold:
    question: str
    sensitive: bool = False


@dataclass
class TakeMessage:
    text: str


@dataclass
class EndCall:
    pass


@dataclass
class Category:
    value: str


@dataclass
class Outcome:
    status: str
    summary: str


@dataclass
class SendLocation:
    pass


@dataclass
class SecurityAlert:
    kind: str
    detail: str


@dataclass
class Refuse:
    """The model heard a request for a code or account details that the patterns in
    guardrails.py missed (often misheard words on a noisy line)."""

    kind: str


Action = Say | Hold | TakeMessage | EndCall | Category | Outcome | SendLocation | SecurityAlert | Refuse


# ---------------------------------------------------------------- parsing
_TAG_RE = re.compile(r"\[(HOLD|MESSAGE|END_CALL|CATEGORY|OUTCOME|SEND_LOCATION|SECURITY)(?::\s*([^\]]*))?\]",
                     re.I)
# Any closed bracket: a known tag, or one a small model made up ("[RAHUL'S LOCATION: in
# Goa]", "[smiles]"). Nothing in brackets is ever spoken.
_BRACKET_RE = re.compile(r"\[[^\[\]\n]{0,400}\]")
# Words that say the caller is being asked to wait while the user is asked. A HOLD after
# a reply with none of them is one the model added after already answering.
_HOLD_WORDS = re.compile(r"\b(check|checking|ask|asking|hold|holding|moment|second|sec|minute|wait|confirm|find out"
                         r"|get back|let me see)\b", re.I)
# What the model may name in [SECURITY: ...]; anything else counts as a code ("otp").
_SECURITY_KINDS = ("otp", "pin", "password", "card", "account", "balance")
_SENTENCE_END = re.compile(r"([.!?।]+[\"')\]]?)(\s+|$)|\n+")
# A model that was handed a prompt without the assistant header writes the header itself
# ("assistant\n\nSure..."); that word must never be spoken.
_LEAKED_ROLE = re.compile(r"\s*(?:<\|start_header_id\|>\s*)?assistant\s*(?:<\|end_header_id\|>)?[ \t]*(?::|\n|$)", re.I)
_ROLE_HEADS = ("assistant", "<|start_header_id|>assistant<|end_header_id|>")
# A model's reasoning, when the server leaves it in the reply text: never spoken.
_THINK = re.compile(r"<think>.*?</think>\s*", re.S | re.I)


def _maybe_role_header(head: str) -> bool:
    """Whether the start of a reply could still turn out to be a leaked role header."""
    h = head.lstrip().lower()
    return any(r.startswith(h) for r in _ROLE_HEADS) or bool(
        re.fullmatch(r"(?:<\|start_header_id\|>\s*)?assistant\s*(?:<\|end_header_id\|>)?[ \t]*", h)
    )


# Words too common to tie a question to a note.
_COMMON = frozenset("""
what when where which while there their them they this that these those with from have has had will would
could should about right please tell know want wanted come came coming call calling called talk speak just
your yours here does doing done been being into then than also some like said says saying cant okay sure
sir madam brother sister today now time going need needs much many very more only even still well hello
back until
""".split())
# Asking when the user can be reached: the away status answers it.
_WHEN_REACHABLE = re.compile(r"\b(when|what time|free|available|reach|back|return|busy)\b", re.I)
# What only the user can decide during a delivery (the details don't answer it).
_OWNER_DECISION = re.compile(r"\b(leave|left|keep|neighbou?r|guard|security|watchman|reception|cash|pay|paid|"
                             r"payment|cod|cancel\w*|return\w*|resched\w*|tomorrow|later|accept\w*|damaged?|"
                             r"sign|signature|replace\w*|refund\w*)\b", re.I)
# A hold question about what the caller's own words meant, which the user can't answer.
_ASKS_MEANING = re.compile(r"\b(mean|meant|meaning|referring|clarify|unclear)\b", re.I)
# The labels of the delivery details (models.Location.describe), as a reply may copy them.
_DETAIL_LABEL = re.compile(r"^\s*(address|building|floor\s*/\s*unit|landmarks?|gate\s*/\s*entry|"
                           r"nearby(\s*\(from map pin\))?|map pin)\s*:\s*", re.I)


def _content_words(text: str, profile: Profile) -> set[str]:
    names = {profile.user_name.lower(), profile.assistant_name.lower()}
    return {w for w in re.findall(r"[^\W\d_]{4,}", text.lower()) if w not in _COMMON and w not in names}


def _made_up_tag(inner: str) -> bool:
    """A bracket that isn't one of ours and isn't meant to be heard: a label of the
    model's own ("RAHUL'S LOCATION: in Goa"), or a stage direction or a translation of
    a word or two ("smiles", "Hello"). A whole sentence in brackets is neither."""
    label, colon, _ = inner.partition(":")
    if colon and re.fullmatch(r"[A-Z0-9 _'’-]{2,40}", label.strip()):
        return True
    return len(re.findall(r"\w+", inner)) <= 2 and not re.search(r"[.!?।]", inner)


def _tag_to_action(name: str, payload: str) -> Action | None:
    name = name.upper()
    payload = (payload or "").strip()
    if name == "HOLD":
        return Hold(payload or "The caller has a question.")
    if name == "MESSAGE":
        return TakeMessage(payload)
    if name == "END_CALL":
        return EndCall()
    if name == "CATEGORY":
        return Category(payload.lower() or "unknown")
    if name == "SEND_LOCATION":
        return SendLocation()
    if name == "SECURITY":
        low = payload.lower()
        return Refuse(next((k for k in _SECURITY_KINDS if k in low), "otp"))
    if name == "OUTCOME":
        status, _, summary = payload.partition("|")
        return Outcome(status.strip().lower() or "unknown", summary.strip())
    return None


class TagStreamParser:
    """Splits a streamed LLM reply into speakable sentences and control tags.

    Sentences are released as soon as they end, so text-to-speech can start on
    the first sentence while the model is still writing the second one.
    """

    def __init__(self) -> None:
        self.buf = ""
        self._head_checked = False

    def feed(self, chunk: str) -> list[Action]:
        self.buf += chunk
        return self._drain(final=False)

    def close(self) -> list[Action]:
        return self._drain(final=True)

    def _drain(self, final: bool) -> list[Action]:
        held = self._hold_back_thinking(final)
        out = self._drain_text(final)
        self.buf += held
        return out

    def _hold_back_thinking(self, final: bool) -> str:
        """Drops finished <think> blocks and holds back one still being written (it is
        dropped if the reply ends inside it). Returns the held-back text."""
        self.buf = _THINK.sub("", self.buf)
        start = self.buf.lower().find("<think>")
        if start == -1:
            return ""
        held, self.buf = self.buf[start:], self.buf[:start]
        return "" if final else held

    def _sentence_end(self, final: bool) -> re.Match | None:
        """Where the first sentence in the buffer ends, if it does: the full stop of
        "Dr." or of "No." before a number doesn't end one."""
        for m in _SENTENCE_END.finditer(self.buf):
            if m.group(1) is None or m.group(1).rstrip("\"')]") != "." or "\n" in m.group(2):
                return m
            after = self.buf[m.end() :]
            ends = full_stop_ends_sentence(self.buf[: m.start()], after if after or final else None)
            if ends is None:
                return None  # wait for the next words
            if ends:
                return m
        return None

    def _drain_text(self, final: bool) -> list[Action]:
        out: list[Action] = []
        if not self._head_checked:
            leaked = _LEAKED_ROLE.match(self.buf)
            if leaked and (final or self.buf[leaked.end() - 1 : leaked.end()] in (":", "\n")):
                self.buf = self.buf[leaked.end() :]
            elif not final and _maybe_role_header(self.buf):
                return out  # wait for more text before deciding
            self._head_checked = True
        while True:
            # Never cut inside a tag that hasn't closed yet.
            open_idx = self.buf.rfind("[")
            pending_tag = open_idx != -1 and "]" not in self.buf[open_idx:]
            tag = _BRACKET_RE.search(self.buf)
            sent = self._sentence_end(final)
            if tag and (not sent or tag.start() <= sent.start()):
                before = self.buf[: tag.start()].strip()
                if before:
                    out.append(Say(before))
                known = _TAG_RE.fullmatch(tag.group(0))
                if known:
                    action = _tag_to_action(known.group(1), known.group(2) or "")
                    if action:
                        out.append(action)
                elif _made_up_tag(tag.group(0)[1:-1]):
                    log.info("Dropped a made-up tag from the reply: %s", tag.group(0)[:80])
                else:
                    # A whole sentence put in brackets: say it, without the brackets.
                    out.append(Say(tag.group(0)[1:-1].strip()))
                self.buf = self.buf[tag.end() :]
                continue
            if sent and not (pending_tag and open_idx < sent.end()):
                text = self.buf[: sent.end()].strip()
                self.buf = self.buf[sent.end() :]
                if text and re.search(r"\w", text):
                    out.append(Say(text))
                continue
            break
        if final:
            rest = re.sub(r"\[[^\]]*$", "", self.buf).strip()  # drop a dangling half tag
            if rest and re.search(r"\w", rest):
                out.append(Say(rest))
            self.buf = ""
        return out


# ---------------------------------------------------------------- conversation
@dataclass
class Conversation:
    """The LLM side of one call.

    The message list sent to the model is always one system message (the call's
    prompt plus this turn's context: delivery details, reply language) followed by
    alternating user/assistant turns, and it always ends with a user turn. Notes from
    the user's side (a hold answer, "the call just connected") are user turns marked
    as private notes, never trailing system messages. An answered call's turns start
    with the greeting the caller heard, as the assistant's own first turn: told about
    it only in the system message, small models said it again as their first reply.
    """

    profile: Profile
    llm: LLM
    system_prompt: str
    caller_number: str = ""
    is_contact: bool = False
    outbound: bool = False
    category: str = "unknown"
    history: list[Message] = field(default_factory=list)
    opening: str = ""  # the greeting the caller heard, in English (answered calls)
    can_text: bool = False  # whether this phone line can send the caller an SMS
    language: str = ""  # the caller's language; empty until they speak
    vip: bool = False  # the caller is on the user's VIP list
    # The English of what the user wrote in another language (instructions, notes,
    # directions), from the engine's translation cache.
    english: Callable[[str], str] = field(default=lambda t: t, repr=False)
    # Whether this turn goes through English: the caller's words were translated into
    # English for the model, and its English reply is translated back for the caller.
    pivot: bool = False
    # Whether the call can translate (the model then always writes English), and the
    # languages it can speak when it can't.
    translates: bool = False
    speakable: list[str] = field(default_factory=lambda: ["en"])
    heard: list[str] = field(default_factory=list)  # the other party's own words
    goal: str = ""  # what a call made for the user is for (Task.goal)
    _delivery: bool = False
    _turns: int = 0
    _messages_taken: int = 0
    _hold_rechecked: bool = False

    @classmethod
    def inbound(cls, profile: Profile, llm: LLM, number: str, contact_name: str, speakable: list[str],
                can_text: bool = False, vip: bool = False,
                english: Callable[[str], str] | None = None, translates: bool = False) -> "Conversation":
        can_text = can_text and bool(number)
        english = english or (lambda t: t)
        prompt = prompts.inbound_system_prompt(profile, number, contact_name, speakable, can_text,
                                               opening_line=opening_line(profile, english), vip=vip,
                                               english=english)
        return cls(profile, llm, prompt, caller_number=number, is_contact=bool(contact_name),
                   category="contact" if contact_name else "unknown", can_text=can_text, vip=vip,
                   english=english, opening=opening_line(profile, english), translates=translates,
                   speakable=list(speakable))

    @classmethod
    def for_task(cls, profile: Profile, llm: LLM, task: Task, speakable: list[str],
                 english: Callable[[str], str] | None = None, translates: bool = False) -> "Conversation":
        english = english or (lambda t: t)
        prompt = prompts.outbound_system_prompt(profile, task, speakable, english)
        return cls(profile, llm, prompt, caller_number=task.number, outbound=True, category="task",
                   english=english, translates=translates, speakable=list(speakable), goal=task.goal)

    # What the assistant is allowed to say out loud, number-wise.
    def allowed_numbers(self) -> set[str]:
        p = self.profile
        texts = [p.location.address, p.location.building, p.location.floor_unit, p.location.landmarks,
                 p.location.gate_instructions, p.location.geocoded_hint, self.caller_number]
        texts += [n.text for n in p.knowledge]
        texts += self.heard
        for m in self.history:
            if m["role"] != "user":
                continue
            # Numbers the other party said; on our own outbound calls also those in the
            # user's notes (the booking time they agreed to, say).
            if self.outbound or not prompts.is_private_note(m["content"]):
                texts.append(m["content"])
        return published_numbers(*texts)

    def system_message(self) -> str:
        """The call's prompt for this turn. What changes during a call goes at the end,
        after the part a local LLM keeps cached: once it's a delivery, the delivery
        details, then the caller's language (when it is translated)."""
        note = prompts.language_note(self.language, self.pivot, self.translates, self.speakable)
        parts = [self.system_prompt.replace(prompts.LANGUAGE_SLOT, note, 1).rstrip()]
        if self._delivery:
            rules = prompts.call_rules(self.profile, prompts.Caller(self.caller_number, self.is_contact, self.vip),
                                       self.english)
            parts.append(prompts.delivery_context(self.profile, self.can_text, rules.delivery, rules.delivery_facts,
                                                  self.english))
        if self.pivot:
            parts.append(prompts.caller_language_line(self.language))
        return "\n\n".join(parts)

    def first_turn_warm_up_messages(self, language: str) -> list[Message]:
        """The start of this call's first reply request as it will most likely be: a
        delivery partner speaking ``language``. Sent while the greeting plays and the
        caller talks, so a local LLM has it cached by the time their words are in:
        for a delivery in that language only their words are then new, and otherwise
        only what follows the delivery details (the language line, the greeting, their
        words), instead of the whole end of the prompt."""
        saved = self.language, self.pivot, self._delivery
        self.language = language
        self.pivot = self.translates and language != "en"
        self._delivery = not self.outbound
        try:
            return self._messages(self.history + [{"role": "user", "content": "Hello?"}])
        finally:
            self.language, self.pivot, self._delivery = saved

    def _messages(self, history: list[Message] | None = None) -> list[Message]:
        """System message first, then strictly alternating turns ending with a user turn
        (strict chat templates such as Gemma's reject anything else)."""
        turns: list[Message] = []
        greeting: list[Message] = [
            {"role": "user", "content": prompts.call_answered_note(self.profile.user_name)},
            {"role": "assistant", "content": self.opening},
        ] if self.opening else []
        for m in greeting + (self.history if history is None else history)[-30:]:
            if m["role"] not in ("user", "assistant") or not m["content"].strip():
                continue
            if turns and turns[-1]["role"] == m["role"]:
                turns[-1] = {"role": m["role"], "content": turns[-1]["content"] + "\n" + m["content"]}
            else:
                turns.append({"role": m["role"], "content": m["content"]})
        while turns and turns[0]["role"] != "user":
            turns.pop(0)
        if not turns or turns[-1]["role"] != "user":
            raise RuntimeError("the conversation has no new turn to answer")
        return [{"role": "system", "content": self.system_message()}, *turns]

    def warm_up_messages(self) -> list[Message]:
        """A request shaped like a real first turn, so a local LLM loads the model and
        caches the prompt before the first call."""
        return self._messages([{"role": "user", "content": "Hello?"}])

    def opening_line(self) -> str:
        return opening_line(self.profile, self.english)

    def fixed_say(self, key: str) -> Say:
        """A fixed line; the history keeps it in the language the model is working in."""
        english = fill(phrase(key, "en"), self.profile.user_name, self.profile.assistant_name)
        said = english if self.pivot else fill(phrase(key, self.language), self.profile.user_name,
                                                self.profile.assistant_name)
        self.history.append({"role": "assistant", "content": said})
        return Say(english, fixed=key)

    async def respond(self, text: str, language: str = "en", english: str | None = None) -> AsyncIterator[Action]:
        """Handle one turn from the other party. ``english`` is the same words in
        English when they were translated: the model then works in English (history
        included) and its reply is translated back. The safety checks look at both."""
        self._turns += 1
        self.language = language or self.language
        self.pivot = english is not None and self.language != "en"
        self.heard.append(text)
        self.history.append({"role": "user", "content": english if self.pivot else text})

        match = detect_sensitive_request(text, english)
        if match:
            yield SecurityAlert(match.kind, text)
            yield self.fixed_say("refusal")
            return

        if not self.outbound and self.category in ("unknown", "contact"):
            hint = classify_utterance(text, english)
            if hint == "spam" and not self.is_contact and not self.vip:
                self.category = "spam"
                yield Category("spam")
                yield self.fixed_say("spam_decline")
                yield EndCall()
                return
            if hint == "delivery":
                self._enter_delivery_mode()
                yield Category("delivery")

        async with aclosing(self._generate()) as actions:
            async for action in actions:
                yield action

    async def resume_after_hold(self, answer: str | None) -> AsyncIterator[Action]:
        """``answer``: what the user replied, in English (or the caller's language when
        the call doesn't go through English)."""
        note = (
            prompts.hold_answer_note(self.profile.user_name, answer)
            if answer
            else prompts.hold_timeout_note(self.profile.user_name)
        )
        self.history.append({"role": "user", "content": note})
        async with aclosing(self._generate()) as actions:
            async for action in actions:
                yield action

    async def start_outbound(self) -> AsyncIterator[Action]:
        """Used when nobody speaks first after an outbound call connects."""
        self.history.append({"role": "user", "content": prompts.outbound_kickoff_note(self.profile.user_name)})
        async with aclosing(self._generate()) as actions:
            async for action in actions:
                yield action

    def _said_why_calling(self) -> bool:
        """On a call made for the user: whether anything said so far was about its goal
        (a bare "Hello, this is Maya, Rahul's assistant" isn't)."""
        said = [m["content"] for m in self.history if m["role"] == "assistant"]
        if not self.goal:
            return bool(said)
        goal = _content_words(self.goal, self.profile)
        return any(goal & _content_words(text, self.profile) for text in said)

    def _enter_delivery_mode(self) -> None:
        self.category = "delivery"
        self._delivery = True

    def _hold_recheck(self, question: str) -> str:
        """The private note to send instead of putting the caller on hold, or "" to hold.

        Small models hold for things they could handle themselves: a fact from the
        user's notes (or the away status) the caller's words are about, the caller's
        own unclear words ("Who is Anand? What is water gas scanning?"), or wanting to
        talk to a user who set an away status. Each call gets this once."""
        facts = self._facts_for_caller()
        away = prompts.away_sentence(self.profile, self.english)
        said = self.history[-1]["content"] if self.history and self.history[-1]["role"] == "user" else ""
        words = _content_words(question + " " + said, self.profile)
        fact = ""
        if away and (words & _content_words(away, self.profile) or _WHEN_REACHABLE.search(question + " " + said)):
            fact = away
        else:
            fact = next((f for f in facts if words & _content_words(f, self.profile)), "")
        unclear = _ASKS_MEANING.search(question) is not None
        if self._delivery and not _OWNER_DECISION.search(question):
            # Its details answer most of what a delivery partner asks, whatever the words
            # (a misheard "outside the college" still means "where do I come?").
            return prompts.delivery_hold_recheck_note(self.profile.user_name)
        if not (fact or unclear or away):
            return ""
        return prompts.hold_recheck_note(self.profile.user_name, fact=fact, unclear=unclear,
                                         away="" if fact == away else away)

    def _writes_english(self) -> bool:
        """Whether the model's words (and so lines made from English) reach the caller
        in their language: it writes English for them, translated when needed."""
        return bool(self.pivot or self.translates or self.language in ("", "en"))

    def _facts_for_caller(self) -> list[str]:
        """What the user's notes let the assistant tell this caller (with the delivery
        details once it's a delivery)."""
        rules = prompts.call_rules(self.profile, prompts.Caller(self.caller_number, self.is_contact, self.vip),
                                   self.english)
        return rules.general_facts + rules.caller_facts + (rules.delivery_facts if self._delivery else [])

    def _answered_already(self, spoken: list[str]) -> bool:
        """Whether this reply, before its HOLD, gave the caller an answer from what the
        user lets it say (a note, the away status) instead of asking them to wait: six
        words or more, none about checking or holding, and words from such a note.
        Only judged on answered calls, when the model writes English (with translation
        it always does); on a call made for the user, a HOLD asks them to decide on an
        offer and is always kept."""
        if self.outbound or not spoken or not self._writes_english():
            return False
        text = " ".join(spoken)
        if len(re.findall(r"\w+", text)) < 6 or _HOLD_WORDS.search(text):
            return False
        known = self._facts_for_caller() + [prompts.away_sentence(self.profile, self.english)]
        words = _content_words(text, self.profile)
        return any(words & _content_words(k, self.profile) for k in known if k)

    async def _generate(self, retry_empty: bool = True) -> AsyncIterator[Action]:
        """``retry_empty``: an empty reply is asked for once more before the caller is
        asked to repeat themselves."""
        parser = TagStreamParser()
        empty = False
        spoken: list[str] = []
        allowed = self.allowed_numbers()
        stop = False
        acted = False  # put them on hold, ended the call or texted them
        # The model can decide it's a delivery mid-reply. Its words then were written
        # without the delivery details (small models make an address up), so the reply
        # is started again with them in the prompt.
        again = False
        # A HOLD about something the user's notes for this caller already answer: the
        # model is asked once to answer from the note instead (small models hold for
        # facts they were given).
        recheck = ""

        def handle(actions: list[Action]):
            nonlocal stop, acted, again, recheck
            for a in actions:
                if isinstance(a, Say) and self._writes_english():
                    # "Address: Road No. 12..." copied from the delivery details: say it
                    # without the label.
                    a = Say(_DETAIL_LABEL.sub("", a.text)) if _DETAIL_LABEL.match(a.text) else a
                if isinstance(a, Say):
                    res = scrub_outgoing(a.text, allowed)
                    if res.blocked:
                        yield SecurityAlert("blocked_output", a.text)
                        continue
                    spoken.append(res.text)
                    yield Say(res.text)
                elif isinstance(a, Refuse):
                    # The same as a request the patterns caught: the fixed refusal, an
                    # alert, and nothing else from the model this turn.
                    if spoken:  # said before the tag; the refusal follows it in the history
                        self.history.append({"role": "assistant", "content": " ".join(spoken)})
                        spoken.clear()
                    acted = True
                    yield SecurityAlert(a.kind, self.heard[-1] if self.heard else "")
                    yield self.fixed_say("refusal")
                    stop = True
                    return
                elif isinstance(a, Category):
                    if a.value == "delivery":
                        again = not self._delivery and not self.outbound
                        self._enter_delivery_mode()
                    self.category = a.value if not self.outbound else self.category
                    yield a
                    if again:
                        stop = True
                        return
                else:
                    if isinstance(a, Hold) and self._answered_already(spoken):
                        # Small models answer from what they know and then add a HOLD
                        # anyway; the caller has their answer, so nobody is put on hold.
                        log.info("Ignored a HOLD after a reply that already answered: %r", a.question[:80])
                        continue
                    if (isinstance(a, Hold) and self.outbound and not self._hold_rechecked
                            and not self._said_why_calling()
                            and not re.search(r"\d", a.question)
                            and not re.search(r"\d", self.history[-1]["content"] if self.history else "")):
                        # On a call made for the user, a HOLD before saying why it called
                        # (the place only said hello, with no time or price to offer) has
                        # nothing to ask the user about.
                        log.info("The model held before saying why it called; asking it again: %r", a.question[:80])
                        self._hold_rechecked = True
                        recheck = prompts.outbound_hold_recheck_note(self.profile.user_name)
                        stop = True
                        return
                    if isinstance(a, Hold) and not self.outbound and not self._hold_rechecked:
                        if (not self._delivery and self.category in ("unknown", "contact")
                                and classify_utterance(a.question) == "delivery"):
                            # "What is the delivery detail?": the model heard a delivery the
                            # caller's (misheard) words didn't show. Its details answer that.
                            self._enter_delivery_mode()
                            yield Category("delivery")
                        recheck = self._hold_recheck(a.question)
                        if recheck:
                            log.info("Asking the model once more before holding: %r", a.question[:80])
                            self._hold_rechecked = True
                            stop = True
                            return
                    if isinstance(a, (Hold, EndCall)) and not spoken and not acted:
                        # Small models sometimes do this without a word; nobody is put on
                        # hold or hung up on in silence.
                        log.warning("The model chose %s without saying anything; saying a fixed line first.",
                                    type(a).__name__)
                        yield self.fixed_say("hold_check" if isinstance(a, Hold) else "goodbye")
                    elif isinstance(a, TakeMessage) and not spoken and not acted:
                        # A message tag on its own: tell the caller it was taken, rather
                        # than asking them to say it again; with an away status, say it too
                        # (the caller usually wants to know when to reach the user).
                        away = prompts.away_sentence(self.profile, self.english)
                        if away and not self._messages_taken and self._writes_english():
                            line = f"{away} I'll pass your message on."
                            spoken.append(line)
                            yield Say(line)
                        else:
                            yield self.fixed_say("message_again" if self._messages_taken else "message_taken")
                    if isinstance(a, TakeMessage):
                        self._messages_taken += 1
                    acted = acted or isinstance(a, (Hold, EndCall, SendLocation, TakeMessage))
                    yield a
                    if isinstance(a, Hold):
                        stop = True  # wait for the user before saying anything else
                        return

        try:
            # aclosing: when the turn is cancelled (hang-up, barge-in) the HTTP stream is
            # closed at once, which tells Ollama to stop generating.
            async with aclosing(self.llm.stream(self._messages())) as chunks:
                async for chunk in chunks:
                    for out in handle(parser.feed(chunk)):
                        yield out
                    if stop:
                        break
            if not stop:
                for out in handle(parser.close()):
                    yield out
                if not again and not recheck and not spoken and not acted:
                    # An empty reply (or one that was all tags) would leave the caller
                    # waiting in silence: the model is asked once more, then the caller.
                    if retry_empty:
                        log.warning("The model's reply had nothing to say to the caller; asking it again.")
                        empty = True
                    else:
                        log.warning("The model's reply had nothing to say to the caller; asking them to repeat.")
                        yield self.fixed_say("fallback")
        finally:
            # Keep what was actually said, even if the turn was cut short.
            if spoken:
                self.history.append({"role": "assistant", "content": " ".join(spoken)})
        if empty:
            self.history.append({"role": "user", "content": prompts.empty_reply_note(self.profile.user_name)})
            async with aclosing(self._generate(retry_empty=False)) as actions:
                async for action in actions:
                    yield action
            return
        if recheck:
            self.history.append({"role": "user", "content": recheck})
            async with aclosing(self._generate()) as actions:
                async for action in actions:
                    yield action
            return
        if again:
            if spoken:
                # Said before the tag: the new reply goes on from it.
                self.history.append({"role": "user", "content": prompts.delivery_known_note(self.profile.user_name)})
            async with aclosing(self._generate()) as actions:
                async for action in actions:
                    yield action

    async def summarize(self, transcript: str, goal: str = "") -> "CallSummary":
        """``goal``: what a call made for the user was for, when it ended without a
        result; the summary then also says how it went (``CallSummary.outcome``)."""
        system = prompts.SUMMARY_PROMPT.format(user=self.profile.user_name)
        if goal:
            system += prompts.SUMMARY_OUTCOME.format(user=self.profile.user_name, goal=goal)
        msgs: list[Message] = [
            {"role": "system", "content": system},
            {"role": "user", "content": transcript[-6000:]},
        ]
        out = []
        try:
            async for chunk in self.llm.stream(msgs):
                out.append(chunk)
        except Exception as e:  # a summary is nice to have; the transcript is kept anyway
            log.warning("call summary failed: %s", e)
            return CallSummary("")
        return parse_summary("".join(out))


@dataclass
class CallSummary:
    text: str
    urgent: bool = False
    action_items: list[str] = field(default_factory=list)
    outcome: str = ""  # only when asked for: booked, available, unavailable, conveyed or failed


_LABEL = re.compile(r"^\s*[*_#]*\s*(summary|urgent|outcome|action items?|actions?|to ?dos?|next steps?)\s*[*_]*"
                    r"\s*:\s*[*_]*\s*(.*)$", re.I)
_OUTCOMES = ("booked", "available", "unavailable", "conveyed", "failed")
_NOTHING = ("none", "no", "nothing", "-", "n/a")


def parse_summary(raw: str) -> CallSummary:
    """Reads the model's "Summary: / Urgent: / Actions:" answer. A model that ignores
    the format still gives a summary: its whole answer."""
    text = re.sub(r"\[[^\]]*\]", "", raw).strip()
    text = re.sub(r"^(here is|here's)[^:\n]*:\s*", "", text, flags=re.I).strip()
    summary: list[str] = []
    urgent = False
    outcome = ""
    actions: list[str] = []
    section = ""
    labelled = False
    for line in text.splitlines():
        m = _LABEL.match(line)
        if m:
            labelled = True
            label, item = m.group(1).lower(), m.group(2).strip()
            section = label if label in ("summary", "urgent", "outcome") else "actions"
            if section == "urgent":
                urgent = item.lower().startswith(("yes", "true"))
                continue
            if section == "outcome":
                word = re.match(r"[*_\s<]*(\w+)", item)
                outcome = word.group(1).lower() if word and word.group(1).lower() in _OUTCOMES else ""
                section = ""
                continue
        else:
            item = line.strip()
        if not item:
            continue
        if section == "actions":
            item = re.sub(r"^([-*•]|\d+[.)])\s*", "", item).strip()
            if item and item.lower().rstrip(".") not in _NOTHING:
                actions.append(item)
        elif section in ("summary", ""):
            summary.append(item)
    if not labelled:
        return CallSummary(text)
    return CallSummary(" ".join(summary).strip(), urgent, actions[:5], outcome)


def greeting_parts(profile: Profile, english: Callable[[str], str] = lambda t: t) -> list[tuple[str, str]]:
    """The greeting as (fixed line key or "" for the away status, its English)."""
    def line(key: str) -> tuple[str, str]:
        return key, fill(phrase(key, "en"), profile.user_name, profile.assistant_name)

    away = prompts.away_sentence(profile, english)
    middle = ("", away) if away else line("greeting_busy")
    return [line("greeting_intro"), middle, line("greeting_help")]


def opening_line(profile: Profile, english: Callable[[str], str] = lambda t: t) -> str:
    """The English greeting, e.g. "Hi, this is Ava, Rahul's assistant. Rahul is in a
    meeting until 3 PM. How can I help?" """
    return " ".join(text for _, text in greeting_parts(profile, english))
