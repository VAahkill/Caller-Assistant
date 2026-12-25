"""The message list sent to the LLM: one system message, then alternating turns that
always end with a user turn, on every path. A list that ends with a system message
makes Ollama's llama3.1 template leave out the assistant header, and the model then
says "assistant" out loud and drifts into another language."""

import asyncio

import pytest

from opencall.agent import Conversation, Say, TagStreamParser
from opencall.models import Location, Profile, Task, TaskKind
from opencall.providers.llm import ScriptedLLM
from opencall.telephony.queue_bridge import QueueBridge


def assert_well_formed(messages):
    roles = [m["role"] for m in messages]
    assert roles[0] == "system" and "system" not in roles[1:], roles
    turns = roles[1:]
    assert turns and turns[0] == "user" and turns[-1] == "user", roles
    assert all(a != b for a, b in zip(turns, turns[1:])), roles  # strictly alternating
    assert all(m["content"].strip() for m in messages), messages


class CheckedLLM(ScriptedLLM):
    """A scripted LLM that fails the test if any request is badly ordered."""

    async def stream(self, messages):
        if not messages[0]["content"].startswith("Summarise"):
            assert_well_formed(messages)
        async for chunk in super().stream(messages):
            yield chunk


def profile() -> Profile:
    return Profile(
        user_name="Rahul",
        location=Location(address="Flat 402, Road No. 3, Banjara Hills", landmarks="Opposite Apollo Pharmacy"),
    )


def inbound(llm, contact="") -> Conversation:
    return Conversation.inbound(profile(), llm, "+919876543210", contact, ["en", "hi", "te", "ta"])


async def drain(actions):
    return [a async for a in actions]


async def test_plain_turn():
    llm = CheckedLLM(lambda m: "May I know who's calling?")
    conv = inbound(llm)
    await drain(conv.respond("Hi, is Rahul there?", "en"))
    sent = llm.calls[-1]
    # The turns start with the greeting the caller heard, as the assistant's own turn.
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1]["content"].startswith("[Private note") and sent[2]["content"] == conv.opening_line()
    assert sent[3]["content"] == "Hi, is Rahul there?"
    assert "LANGUAGE: always write plain English" in sent[0]["content"]


async def test_delivery_context_lives_in_the_system_message():
    llm = CheckedLLM(lambda m: "Come to the green gate.")
    conv = inbound(llm)
    await drain(conv.respond("నాకు స్విగ్గీ ఆర్డర్ ఉంది, ఎక్కడికి రావాలి?", "te"))
    sent = llm.calls[-1]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert "Opposite Apollo Pharmacy" in sent[0]["content"]
    assert "the caller is speaking Telugu. Reply only in Telugu, written in Telugu script." in sent[0]["content"]
    # Still there on the next turn, and still before the turns.
    await drain(conv.respond("నేను అపోలో ఫార్మసీ దగ్గర ఉన్నాను", "te"))
    assert [m["role"] for m in llm.calls[-1]] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert "DELIVERY:" in llm.calls[-1][0]["content"]


async def test_delivery_found_by_the_model_also_goes_to_the_system_message():
    replies = iter(["[CATEGORY: delivery] Sure, where are you now?", "[CATEGORY: delivery] Sure, where are you now?",
                    "Take the left after the temple."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    await drain(conv.respond("Hello, I'm outside, which way?", "en"))
    # That reply was written without the delivery details, so it is made again with them.
    assert "DELIVERY:" not in llm.calls[0][0]["content"]
    assert "DELIVERY:" in llm.calls[1][0]["content"]
    await drain(conv.respond("Near the temple", "en"))
    assert "DELIVERY:" in llm.calls[2][0]["content"]


@pytest.mark.parametrize("answer", ["Tell her 9 PM works", None])
async def test_hold_answer_and_timeout_are_private_user_notes(answer):
    replies = iter(["Let me check with Rahul. [HOLD: Is Rahul free at 8?]", "Thanks for holding!"])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    await drain(conv.respond("Is Rahul free for dinner at 8?", "en"))
    await drain(conv.resume_after_hold(answer))
    last = llm.calls[-1][-1]
    assert last["role"] == "user" and last["content"].startswith("[Private note from Rahul's side")
    assert ("Tell her 9 PM works" in last["content"]) if answer else ("isn't available" in last["content"])
    assert "LANGUAGE: always write plain English" in llm.calls[-1][0]["content"]


async def test_outbound_kickoff_is_a_private_user_note():
    llm = CheckedLLM(lambda m: "Hello, I'm calling for Rahul about a table for 3.")
    task = Task(kind=TaskKind.book, number="+914023456789", goal="Book a table for 3 at 8 PM")
    conv = Conversation.for_task(profile(), llm, task, ["en"])
    await drain(conv.start_outbound())
    sent = llm.calls[-1]
    assert [m["role"] for m in sent] == ["system", "user"]
    assert sent[1]["content"].startswith("[Private note") and "Greet them" in sent[1]["content"]
    assert "LANGUAGE: start in English" in sent[0]["content"]


async def test_turns_stay_alternating_after_interruptions():
    llm = CheckedLLM(lambda m: "Okay.")
    conv = inbound(llm)
    # A turn cut off before the model said anything leaves two user turns in a row,
    # and the user's own words leave two assistant turns in a row.
    conv.history += [{"role": "user", "content": "Hello?"}, {"role": "assistant", "content": "Hi!"},
                     {"role": "assistant", "content": "Rahul says he'll call back."}]
    await drain(conv.respond("Hello? Are you there?", "en"))
    await drain(conv.respond("Okay, thanks", "en"))
    sent = llm.calls[-1]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user", "assistant", "user", "assistant",
                                         "user"]
    assert sent[4]["content"] == "Hi!\nRahul says he'll call back."


async def test_reply_cut_short_is_kept_in_history():
    llm = CheckedLLM(lambda m: "Sure! The gate is green. Come in.")
    conv = inbound(llm)
    actions = conv.respond("Where?", "en")
    first = await actions.__anext__()
    assert first == Say("Sure!")
    await actions.aclose()  # the caller hung up mid-reply
    assert conv.history[-1] == {"role": "assistant", "content": "Sure!"}


async def test_private_notes_do_not_unlock_numbers_on_inbound_calls():
    llm = CheckedLLM(lambda m: "Okay.")
    conv = inbound(llm)
    conv.history.append({"role": "user", "content": "My parcel number is 778899"})
    conv.history.append({"role": "user", "content": "[Private note from Rahul's side; the caller did not say this] Rahul replied: \"4821\""})
    allowed = conv.allowed_numbers()
    assert "778899" in allowed and "4821" not in allowed


def _parse(chunks):
    p = TagStreamParser()
    out = []
    for c in chunks:
        out += p.feed(c)
    return out + p.close()


@pytest.mark.parametrize(
    "reply",
    [
        "assistant\n\nSure, come to the green gate.",
        "  Assistant:  Sure, come to the green gate.",
        "<|start_header_id|>assistant<|end_header_id|>\n\nSure, come to the green gate.",
    ],
)
def test_a_leaked_role_header_is_never_spoken(reply):
    for size in (1, 3, 7, len(reply)):
        out = _parse([reply[i : i + size] for i in range(0, len(reply), size)])
        assert out == [Say("Sure, come to the green gate.")], (size, out)


def test_the_word_assistant_in_a_real_sentence_is_kept():
    assert _parse(["Assistant here", ", how can I help?"]) == [Say("Assistant here, how can I help?")]
    assert _parse(["I'm Rahul's assistant."]) == [Say("I'm Rahul's assistant.")]
    assert _parse(["assistant"]) == []


async def test_every_request_in_a_full_call_is_well_formed(engine):
    """Delivery, hold with an answer, typed interjection and a second turn through the
    real call session."""
    replies = iter([
        "Sure, come past Apollo Pharmacy.",
        "Let me check with Rahul. [HOLD: Can you leave it with the guard?]",
        "Thanks for holding! Rahul says yes, leave it with the guard.",
        "Okay, bye! [END_CALL]",
    ])
    llm = CheckedLLM(lambda m: next(replies))
    engine.llm = llm
    bridge = QueueBridge("roles", "+919876543210")
    call = asyncio.create_task(engine.handle_call(bridge))
    while "roles" not in engine.sessions:
        await asyncio.sleep(0.01)
    s = engine.sessions["roles"]
    await s.handle_text("Swiggy delivery, where should I come?", "en")
    turn = asyncio.create_task(s.handle_text("Can I leave it with the guard?", "en"))
    while not s.record.holds:
        await asyncio.sleep(0.01)
    assert await s.answer_hold(s.record.holds[0].id, "Yes, leave it with the guard")
    await turn
    await s.say_now("Thank you!")
    await s.handle_text("Okay, done", "en")
    await asyncio.wait_for(call, 5)
    assert len([c for c in llm.calls if not c[0]["content"].startswith("Summarise")]) == 4


async def test_a_hold_after_an_answer_is_dropped():
    # The model answered from the user's notes, then added a HOLD anyway.
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Rahul is in Goa until Friday and back on Saturday. [HOLD: Can Kiran come today?]")
    conv = Conversation.inbound(_profile_with_note(), llm, "+919700011122", "Kiran", ["en"])
    out = await drain(conv.respond("Is Rahul in Hyderabad? I wanted to drop by today.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert [a.text for a in out if isinstance(a, Say)] == ["Rahul is in Goa until Friday and back on Saturday."]


async def test_a_hold_after_asking_the_caller_to_wait_is_kept():
    from opencall.agent import Hold
    for said in ("Let me quickly check with Rahul, can you hold on a moment?", "One second, I'll ask him.", "Okay."):
        llm = CheckedLLM(lambda m, said=said: f"{said} [HOLD: Can the plumber come at 4?]")
        conv = inbound(llm)
        out = await drain(conv.respond("I'm Ravi the plumber, can I come at 4?", "en"))
        assert Hold("Can the plumber come at 4?") in out, said


async def test_a_call_made_for_the_user_always_keeps_its_hold():
    # On a booking call the HOLD asks the user to decide on an offer: never skipped.
    from opencall.agent import Hold
    task = Task(number="+914023456789", goal="Book a table for 4 at 8 PM", kind=TaskKind.book)
    llm = CheckedLLM(lambda m: "They have a table for four at half past eight instead. [HOLD: 8:30 instead of 8?]")
    conv = Conversation.for_task(profile(), llm, task, ["en"])
    out = await drain(conv.respond("8 is full, we have 8:30. Okay?", "en"))
    assert Hold("8:30 instead of 8?") in out


async def test_a_bracketed_answer_is_said_and_its_hold_dropped():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "[Rahul is in Goa until Friday and back in Hyderabad on Saturday.]\n"
                               "[HOLD: Is Rahul in Hyderabad right now?]")
    conv = Conversation.inbound(_profile_with_note(), llm, "+919700011122", "Kiran", ["en"])
    out = await drain(conv.respond("Is Rahul in Hyderabad right now?", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert [a.text for a in out if isinstance(a, Say)] == ["Rahul is in Goa until Friday and back in Hyderabad on Saturday."]


def _profile_with_note():
    from opencall.models import KnowledgeNote
    p = profile()
    p.knowledge = [KnowledgeNote(text="Rahul is in Goa until Friday and back in Hyderabad on Saturday.",
                                 share_with="contacts")]
    return p


async def test_a_hold_for_something_a_note_answers_is_asked_again_once():
    from opencall.agent import Hold
    replies = iter(["[HOLD: Is Rahul in Hyderabad today?]", "He's in Goa until Friday, back on Saturday."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.inbound(_profile_with_note(), llm, "+919700011122", "Kiran", ["en"])
    out = await drain(conv.respond("Is Rahul in Hyderabad right now? I wanted to come to his house today.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert [a.text for a in out if isinstance(a, Say)] == ["He's in Goa until Friday, back on Saturday."]
    # The second request carried the note, as a private note from the user's side.
    assert "Before you put them on hold" in llm.calls[-1][-1]["content"]
    assert "Goa until Friday" in llm.calls[-1][-1]["content"]


async def test_the_recheck_happens_once_and_a_real_hold_still_goes_through():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Let me check with Rahul. [HOLD: Can Kiran stay at Rahul's house in Hyderabad?]")
    conv = Conversation.inbound(_profile_with_note(), llm, "+919700011122", "Kiran", ["en"])
    out = await drain(conv.respond("Can I stay at his place in Hyderabad next week?", "en"))
    assert Hold("Can Kiran stay at Rahul's house in Hyderabad?") in out
    assert len(llm.calls) == 2


async def test_no_recheck_when_no_note_is_about_it():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Let me check with Rahul. [HOLD: Can the plumber come at 4 to fix the tap?]")
    conv = Conversation.inbound(_profile_with_note(), llm, "+919876500105", "", ["en"])
    out = await drain(conv.respond("I'm Ravi the plumber, can I come today at 4 to fix the kitchen tap?", "en"))
    assert Hold("Can the plumber come at 4 to fix the tap?") in out
    assert len(llm.calls) == 1  # the contacts-only note isn't this caller's, so no second request


async def test_asking_when_the_user_is_free_gets_the_away_status_before_a_hold():
    from opencall.agent import Hold
    from opencall.models import Away
    p = profile()
    p.away = Away(preset="meeting", message="In a meeting until 3 PM")
    replies = iter(["[HOLD: When can Anand talk to Rahul?]", "He's in a meeting until 3 PM. Shall I take a message?"])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.inbound(p, llm, "+919876500110", "", ["en"])
    out = await drain(conv.respond("When can I talk to Rahul about the water tank cleaning?", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert "Rahul is in a meeting until 3 PM." in llm.calls[-1][-1]["content"]


async def test_a_hold_about_the_callers_own_unclear_words_asks_the_caller_instead():
    from opencall.agent import Hold
    replies = iter(["Let me check. [HOLD: What does the caller mean by water gas scanning?]",
                    "Sorry, could you say that again?"])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.inbound(profile(), llm, "+919876500110", "", ["en"])
    out = await drain(conv.respond("Anand would always talk to Rahul ji about water gas scanning.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert "can't explain what the caller's own words meant" in llm.calls[-1][-1]["content"]


async def test_wanting_the_away_user_gets_the_status_before_a_hold():
    from opencall.agent import Hold
    from opencall.models import Away
    p = profile()
    p.away = Away(preset="meeting", message="In a meeting until 3 PM")
    replies = iter(["Let me check. [HOLD: Can Anand discuss the tank cleaning with Rahul?]",
                    "He's in a meeting until 3 PM. Can I take a message?"])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.inbound(p, llm, "+919876500110", "", ["en"])
    out = await drain(conv.respond("I'm Anand from the society office, about the water tank cleaning.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    note = llm.calls[-1][-1]["content"]
    assert "status for callers is \"Rahul is in a meeting until 3 PM.\"" in note
    assert "own words meant" not in note


async def test_a_question_for_the_user_is_not_taken_for_unclear_words():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Let me check with Rahul. [HOLD: What is Rahul's preferred time for the plumber?]")
    conv = Conversation.inbound(profile(), llm, "+919876500105", "", ["en"])
    out = await drain(conv.respond("I'm the plumber, what time should I come?", "en"))
    assert Hold("What is Rahul's preferred time for the plumber?") in out
    assert len(llm.calls) == 1


async def test_a_real_question_about_a_visit_still_holds():
    # A plumber's visit needs the user's word, however the question is put.
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "[HOLD: who is Ravi and what dapps need fixing?]")
    conv = Conversation.inbound(profile(), llm, "+919876500105", "", ["en"])
    out = await drain(conv.respond("hello i'm plumber ravi can come in at four o'clock today to fix other dapps", "en"))
    assert Hold("who is Ravi and what dapps need fixing?") in out
    assert len(llm.calls) == 1


async def test_a_hold_after_echoing_the_caller_is_kept():
    # Not an answer from the user's notes, so the user still gets asked.
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Got it. You'll be there in six hours. Thanks. [HOLD: Plumber Ravi at 4 PM, okay?]")
    conv = Conversation.inbound(profile(), llm, "+919876500105", "", ["en"])
    out = await drain(conv.respond("I'll be there in six hours. Thanks.", "en"))
    assert Hold("Plumber Ravi at 4 PM, okay?") in out


async def test_a_bare_message_tag_with_an_away_status_says_the_status():
    from opencall.models import Away
    p = profile()
    p.away = Away(preset="meeting", message="In a meeting until 3 PM")
    llm = CheckedLLM(lambda m: "[MESSAGE: Anand, society office: wants to talk about the water tank cleaning]")
    conv = Conversation.inbound(p, llm, "+919876500110", "", ["en"])
    out = await drain(conv.respond("When can I talk to Rahul about the water tank cleaning?", "en"))
    assert [a.text for a in out if isinstance(a, Say)] == [
        "Rahul is in a meeting until 3 PM. I'll pass your message on."]
    assert conv.history[-1] == {"role": "assistant", "content": "Rahul is in a meeting until 3 PM. I'll pass your message on."}


async def test_a_call_for_the_user_that_holds_on_hello_says_why_it_called_first():
    from opencall.agent import Hold
    task = Task(number="+914023456789", goal="Book a table for 4 at 8 PM", kind=TaskKind.book)
    replies = iter(["Sure, I'll check with Rahul right away. [HOLD: What does Rahul want?]",
                    "Hi, I'm Rahul's assistant. I'd like a table for four tonight at 8."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.for_task(profile(), llm, task, ["en"])
    out = await drain(conv.respond("Paradise restaurant, tell me what to do.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert "you haven't said why you're calling" in llm.calls[-1][-1]["content"]
    said = [a.text for a in out if isinstance(a, Say)]
    assert said[0] == "Sure, I'll check with Rahul right away."  # already said before the tag
    assert " ".join(said[1:]) == "Hi, I'm Rahul's assistant. I'd like a table for four tonight at 8."


async def test_a_hold_about_a_known_delivery_gets_the_details_instead():
    from opencall.agent import Hold
    replies = iter(["Got it. You're a delivery partner? Let me confirm with Rahul. "
                    "[HOLD: Is this a food delivery to Road No. 3, Banjara Hills?]",
                    "Sure, it's Flat 402, Road No. 3, Banjara Hills, opposite Apollo Pharmacy."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    out = await drain(conv.respond("Rahul sir has a food order, where is the house?", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert "this is a delivery" in llm.calls[-1][-1]["content"]


async def test_a_delivery_question_only_the_user_can_decide_holds_at_once():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Let me check with Rahul. [HOLD: Can the parcel be left with the neighbour?]")
    conv = inbound(llm)
    out = await drain(conv.respond("Amazon delivery. Nobody is home, can I leave the parcel with the neighbour?", "en"))
    assert Hold("Can the parcel be left with the neighbour?") in out
    assert len(llm.calls) == 1


async def test_a_delivery_question_the_details_dont_cover_still_holds_after_one_try():
    from opencall.agent import Hold
    llm = CheckedLLM(lambda m: "Let me check with Rahul. [HOLD: Is the lift working today?]")
    conv = inbound(llm)
    out = await drain(conv.respond("Amazon delivery. Is the lift working today?", "en"))
    assert Hold("Is the lift working today?") in out
    assert len(llm.calls) == 2


async def test_a_delivery_hold_with_no_delivery_words_is_sent_back_too():
    from opencall.agent import Hold
    replies = iter(["You're outside the college? Let me check with Rahul. "
                    "[HOLD: Can you confirm you're at the college and waiting for Rahul?]",
                    "Please come to Flat 402, Road No. 3, Banjara Hills."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    out = await drain(conv.respond("Rahul sir, I am waiting for you outside the college with the Amazon parcel.", "en"))
    assert not any(isinstance(a, Hold) for a in out)


async def test_labels_copied_from_the_delivery_details_are_not_spoken():
    llm = CheckedLLM(lambda m: "Address: Flat 402, Road No. 3, Banjara Hills\nLandmarks: Opposite Apollo Pharmacy")
    conv = inbound(llm)
    out = await drain(conv.respond("Swiggy order, where is the house?", "en"))
    assert [a.text for a in out if isinstance(a, Say)] == ["Flat 402, Road No. 3, Banjara Hills",
                                                          "Opposite Apollo Pharmacy"]


async def test_an_empty_reply_is_asked_for_again_before_the_caller_is():
    replies = iter(["[DELIVERY: Zomato order for flat 402]", "Okay, see you at the gate."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    out = await drain(conv.respond("Okay sir.", "en"))
    assert [a.text for a in out if isinstance(a, Say)] == ["Okay, see you at the gate."]
    assert "had no words for the caller" in llm.calls[-1][-1]["content"]


async def test_a_hold_asking_for_delivery_details_starts_the_delivery():
    from opencall.agent import Category, Hold
    replies = iter(["Let me check with Rahul. [HOLD: What is the delivery detail?]",
                    "Please come to Flat 402, Road No. 3, Banjara Hills."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = inbound(llm)
    out = await drain(conv.respond("I have brought Jagul sir's Arthur, I'm at the main gate.", "en"))
    assert Category("delivery") in out and not any(isinstance(a, Hold) for a in out)
    assert "Banjara Hills" in llm.calls[-1][0]["content"]  # the details are in the prompt now


async def test_a_bare_greeting_is_not_saying_why_the_call_was_made():
    from opencall.agent import Hold
    task = Task(number="+914023456789", goal="Book a table for 4 at 8 PM", kind=TaskKind.book)
    replies = iter(["Hello, this is Maya, Rahul's assistant.",
                    "Sure, I'll check with Rahul right away. [HOLD: Paradise restaurant, tell me what to do.]",
                    "I'd like to book a table for four tonight at 8."])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.for_task(profile(), llm, task, ["en"])
    await drain(conv.start_outbound())
    out = await drain(conv.respond("Paradise restaurant, tell me what to do.", "en"))
    assert not any(isinstance(a, Hold) for a in out)
    assert "you haven't said why you're calling" in llm.calls[-1][-1]["content"]


async def test_a_hold_after_saying_why_the_call_was_made_goes_through():
    from opencall.agent import Hold
    task = Task(number="+914023456789", goal="Book a table for 4 at 8 PM", kind=TaskKind.book)
    replies = iter(["Hello, I'd like to book a table for four at 8 PM, for Rahul.",
                    "Let me check with Rahul. [HOLD: They only have outdoor seating, is that okay?]"])
    llm = CheckedLLM(lambda m: next(replies))
    conv = Conversation.for_task(profile(), llm, task, ["en"])
    await drain(conv.start_outbound())
    out = await drain(conv.respond("We only have outdoor seating left.", "en"))
    assert Hold("They only have outdoor seating, is that okay?") in out
