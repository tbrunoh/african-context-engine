"""Release 2.5: one conversation. Follow-ups, the conversation's language, place choices, the model's boundaries,
suggestions, speech input on the phone and what ACE keeps. No network."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from test_v2_services import KE, NOW, facilities, prices, warnings, weather

from ace_engine import conversation
from ace_engine.engine import Engine, EngineConfig
from ace_engine.models import Channel, Message, ReplyKind
from ace_engine.router import GroundedGenerator
from ace_engine.server import AceApp
from ace_engine.snapshots import SnapshotStore
from ace_engine.stores import profile_from_doc, profile_to_doc

ROOT = Path(__file__).resolve().parents[1]
TZ = "+255711000201"


def _code(store: SnapshotStore, country: str, name: str) -> str:
    return next(r["code"] for r in store.get("places", country).records if r["name"] == name)


def forecasts(store: SnapshotStore, country: str, names: tuple[str, ...]):
    """One forecast snapshot for a country holding the same synthetic week for every named area."""
    snap = weather(country=country, code=_code(store, country, names[0]), name=names[0])
    base = snap.records[0]
    snap.records[:] = [{**base, "code": _code(store, country, n), "name": n} for n in names]
    return snap


@pytest.fixture()
def store() -> SnapshotStore:
    store = SnapshotStore(ROOT / "snapshots")
    store.put(forecasts(store, "KE", ("Embu", "Nakuru", "Mombasa")))
    store.put(forecasts(store, "TZ", ("Arusha", "Zanzibar Urban/West", "Dodoma")))
    for snap in (warnings(), prices(), facilities()):
        store.put(snap)
    return store


@pytest.fixture()
def engine(store) -> Engine:
    eng = Engine.from_packs(ROOT / "context_packs", snapshots=store, config=EngineConfig(general_answers=True))
    eng.services.clock = lambda: NOW
    return eng


class Model:
    """A stand-in for Gemini that records what it was asked."""

    name, model = "fake", "gemini-flash-latest"

    def __init__(self, rewrite: str = "NONE", answer: str = "Ugali is a stiff porridge of maize flour and water.",
                 suggest: str = '["Rain tomorrow?", "Maize price here"]') -> None:
        self.rewrite, self.answer, self.suggest, self.calls = rewrite, answer, suggest, []

    def generate(self, system: str, prompt: str, timeout_s: float) -> str:
        kind = ("rewrite" if system == conversation.REWRITE_SYSTEM else "answer" if system == conversation.KNOWLEDGE_SYSTEM
                else "suggest" if system == conversation.SUGGEST_SYSTEM
                else "danger" if system == conversation.DANGER_SYSTEM else "compose")
        self.calls.append((kind, prompt))
        return {"rewrite": self.rewrite, "answer": self.answer, "suggest": self.suggest}.get(kind, "")


def talking(engine: Engine, model: Model) -> Engine:
    engine.composer = GroundedGenerator(model)
    return engine


def say(engine, text, sender=KE, channel=Channel.SMS, language=None):
    return engine.handle(Message(channel, sender, text, language=language))


def items(reply):
    return next((a["items"] for a in reply.actions if a.get("type") == "suggestions"), [])


# ---------------------------------------------------------------- follow-ups by rule


def test_a_place_that_is_part_of_several_names_offers_each(engine):
    say(engine, "Will it rain in Arusha this week?", TZ)
    reply = say(engine, "What about Zanzibar?", TZ, Channel.WHATSAPP)
    assert reply.kind is ReplyKind.CLARIFY and reply.text.startswith("Zanzibar? ")
    for name in ("Zanzibar North", "Zanzibar South & Central", "Zanzibar Urban/West"):
        assert name in reply.text
    assert [i["label"] for i in items(reply)] == ["Zanzibar North", "Zanzibar South & Central", "Zanzibar Urban/West"]
    answer = say(engine, "Zanzibar Urban/West", TZ, Channel.WHATSAPP)
    assert answer.kind is ReplyKind.ANSWER and "Zanzibar Urban/West" in answer.text


def test_a_part_name_alone_is_not_an_area_and_direction_words_never_match(engine):
    places = engine.services.places
    assert places.find("Zanzibar", "TZ") is None
    assert [p.name for p in places.candidates("Pemba", "TZ")] == ["North Pemba", "South Pemba"]
    assert places.candidates("north of here", "TZ") == []
    assert places.candidates("my homa is bad today", "KE") == []  # a lower case word in a sentence is no name


def test_an_unknown_place_in_a_follow_up_is_asked_about_never_swapped(engine):
    say(engine, "Will it rain in Embu?")
    reply = say(engine, "What about Gotham?")
    assert reply.kind is ReplyKind.CLARIFY and reply.text.startswith("Gotham?")
    assert "Rain near" not in reply.text  # asked, not answered for the last place named


def test_a_time_or_food_follow_up_keeps_the_service_and_place(engine):
    assert say(engine, "Will it rain in Embu?").kind is ReplyKind.ANSWER
    again = say(engine, "And tomorrow?")
    assert again.kind is ReplyKind.ANSWER and "Embu" in again.text
    say(engine, "Maize price in Embu")
    beans = say(engine, "And beans?")
    assert beans.kind is ReplyKind.ANSWER and "Beans" in beans.text


def test_a_follow_up_with_new_words_is_a_new_question(engine):
    from ace_engine.services import ServiceHub

    assert ServiceHub.follow_up_detail("and tomorrow?", "rain_this_week")
    assert ServiceHub.follow_up_detail("na kesho?", "rain_this_week")
    assert not ServiceHub.follow_up_detail("tomorrow my child has a fever", "rain_this_week")
    assert not ServiceHub.follow_up_detail("and tomorrow?", None)


# ---------------------------------------------------------------- the conversation's language


def test_a_conversation_keeps_its_language_until_the_person_switches(engine):
    first = say(engine, "Will it rain in Arusha this week?", TZ)
    assert first.language == "en"
    assert say(engine, "Dodoma?", TZ).language == "en"  # a bare place name shows no language
    assert say(engine, "mvua kesho Dodoma", TZ).language == "sw"  # Swahili words: the person switched
    assert say(engine, "Arusha?", TZ).language == "sw"


def test_a_first_english_question_from_a_swahili_country_is_answered_in_english(engine):
    assert say(engine, "Will it rain in Dodoma", TZ).language == "en"
    assert say(engine, "weather in Dodoma", "+255711000202").language == "en"


def test_english_service_words_never_turn_nigerian_pidgin_into_english():
    from ace_engine.langid import detect_language

    allowed = ("en", "ha", "yo", "ig", "pcm")
    assert detect_language("wetin be price of rice for Kano", "en", allowed) == "pcm"


# ---------------------------------------------------------------- the model: boundaries


def test_a_loose_follow_up_is_read_by_the_model_and_answered_from_sources(engine):
    model = Model(rewrite="Will it rain in Nakuru this week?")
    talking(engine, model)
    say(engine, "maize price in Nakuru", channel=Channel.WHATSAPP)
    reply = say(engine, "should I worry about the sky over there?", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.ANSWER and "Nakuru" in reply.text
    assert reply.citations and reply.citations[0].fact_id.startswith("snapshot:")
    assert {"type": "followup", "understood": "Will it rain in Nakuru this week?"} in reply.actions
    rewrite = next(p for k, p in model.calls if k == "rewrite")
    assert "Nakuru" in rewrite and "over there?" in rewrite


def test_a_model_may_carry_a_place_forward_but_never_choose_one(engine):
    model = Model(rewrite="Will it rain in Mombasa this week?", answer="NONE")
    talking(engine, model)
    say(engine, "Will it rain in Nakuru?", channel=Channel.WHATSAPP)
    reply = say(engine, "and the coast?", channel=Channel.WHATSAPP)
    assert "Mombasa" not in reply.text and not reply.citations


def test_with_no_source_the_model_adds_general_knowledge_labelled_as_not_checked(engine):
    talking(engine, Model())
    reply = say(engine, "what is ugali?", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.ANSWER
    assert reply.text.startswith("ACE has no checked guidance for that yet. Ugali is")
    assert reply.citations[0].fact_id == "model" and "not checked by ACE" in reply.citations[0].source
    assert {"type": "model_answer", "checked": False} in reply.actions
    talking(engine, Model(answer="Le fonio est une céréale ancienne d'Afrique de l'Ouest."))
    fr = say(engine, "le fonio, c est quoi ?", "+221771000303", Channel.WHATSAPP, language="fr")
    assert fr.kind is ReplyKind.ANSWER and fr.text.endswith("Le fonio est une céréale ancienne d'Afrique de l'Ouest.")
    assert not fr.text.startswith("Le fonio")  # ACE's own sentence comes first


def test_a_general_answer_in_the_wrong_language_is_dropped(engine):
    talking(engine, Model())  # answers in English
    sw = say(engine, "ugali ni nini?", TZ, Channel.WHATSAPP, language="sw")
    assert sw.kind is ReplyKind.CLARIFY and "Ugali is" not in sw.text


def test_the_model_never_answers_on_ussd_voice_the_api_or_mcp(engine):
    model = Model()
    talking(engine, model)
    for channel in (Channel.USSD, Channel.VOICE, Channel.API, Channel.AGENT):
        reply = say(engine, "what is ugali?", channel=channel)
        assert reply.kind is ReplyKind.CLARIFY
    assert not [k for k, _ in model.calls if k in ("answer", "rewrite")]


def test_the_model_writes_only_in_languages_gemini_is_documented_to_understand(engine):
    model = Model()
    talking(engine, model)
    reply = say(engine, "what is ugali?", "+221771000301", Channel.WHATSAPP, language="wo")
    assert reply.kind is ReplyKind.CLARIFY
    assert not [k for k, _ in model.calls if k == "answer"]
    assert "wo" not in conversation.MODEL_LANGUAGES and {"sw", "ha", "am", "zu", "fr"} <= conversation.MODEL_LANGUAGES
    assert len(conversation.MODEL_LANGUAGES) == 16


def test_general_answers_can_be_switched_off_on_their_own(store):
    eng = Engine.from_packs(ROOT / "context_packs", snapshots=store, config=EngineConfig(general_answers=False))
    talking(eng, Model())
    assert say(eng, "what is ugali?", channel=Channel.WHATSAPP).kind is ReplyKind.CLARIFY


@pytest.mark.parametrize("bad", [
    "In Kenya, the police number is 999.", "Call 112 now.", "Piga 999", "Maize sells for KES 3,000 a bag.",
    "A bag costs 50 shillings.", "See https://example.org for more.", "R 25 a kilo", "Take 500 mg of paracetamol.",
    "Give 2 tablets twice a day.", "Mix 20 ml in 20 litres of water.", "Apply 50 kg per hectare."])
def test_a_model_answer_with_a_number_to_call_a_price_or_a_link_is_dropped(engine, bad):
    talking(engine, Model(answer=bad))
    assert say(engine, "what is ugali?", channel=Channel.WHATSAPP).kind is ReplyKind.CLARIFY


def test_general_knowledge_holds_no_digit_at_all():
    # Two audits showed a measure cannot safely be told from a number to call or a price by pattern
    assert conversation.parse_knowledge("Dry maize to 13 percent moisture and plant 30 cm apart.", 400) is None
    assert conversation.parse_knowledge("Plant a seed or a pair of seeds per hole; rains come in two seasons.", 400) is None
    assert conversation.parse_knowledge("Plant seeds after the first good rains.", 400)


def test_an_emergency_never_reaches_the_model_and_is_never_kept(engine):
    model = Model()
    talking(engine, model)
    say(engine, "what is ugali?", channel=Channel.WHATSAPP)
    reply = say(engine, "my child drank paraffin", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.EMERGENCY
    assert not any("paraffin" in p for _, p in model.calls)
    assert engine.profiles.peek(KE).context == []


# ---------------------------------------------------------------- suggestions


def test_suggestions_follow_the_intent_on_whatsapp_and_rcs_only(engine):
    model = Model(suggest='["Rain tomorrow?", "Warnings for Embu", "a suggestion far too long for a chip"]')
    talking(engine, model)
    reply = say(engine, "Will it rain in Embu?", channel=Channel.WHATSAPP)
    assert [i["label"] for i in items(reply)] == ["Rain tomorrow?", "Warnings for Embu"]
    sms = say(engine, "Will it rain in Embu?", "+254711000102", Channel.SMS)
    assert not any(k == "suggest" for k, p in model.calls if "254711000102" in p)
    assert all(i.get("service") for i in items(sms))  # SMS keeps the rule based services, no model call


def test_without_a_model_suggestions_are_two_services_for_the_same_place(engine):
    reply = say(engine, "Will it rain in Embu?", channel=Channel.WHATSAPP)
    assert [i["service"] for i in items(reply)] == ["official_warnings", "market_prices"]
    assert [i["label"] for i in items(reply)] == ["Official warnings", "Market prices"]


def test_suggestions_are_never_offered_after_an_emergency(engine):
    talking(engine, Model())
    assert items(say(engine, "my child drank paraffin", channel=Channel.WHATSAPP)) == []


def test_parse_suggestions_keeps_short_distinct_safe_labels():
    raw = '```json\n["Rain tomorrow?", "rain tomorrow?", "Call 999 now", "https://x.org", "Maize price"]\n```'
    assert conversation.parse_suggestions(raw, "Will it rain?") == ["Rain tomorrow?", "Maize price"]
    assert conversation.parse_suggestions("not json", "q") == []


def test_real_rcs_chips_lead_with_the_suggestions(engine):
    from ace_engine.channels import rcs

    talking(engine, Model())
    reply = say(engine, "Will it rain in Embu?", channel=Channel.RCS)
    assert rcs.chips_for(reply)[:2] == ["Rain tomorrow?", "Maize price here"]


# ---------------------------------------------------------------- the phone


def call(app, path, body):
    raw = json.dumps(body).encode()
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": path, "QUERY_STRING": "", "CONTENT_LENGTH": str(len(raw)),
           "CONTENT_TYPE": "application/json", "wsgi.input": io.BytesIO(raw), "wsgi.url_scheme": "https",
           "HTTP_COOKIE": "ace_try=" + "p" * 32}
    out = {}
    payload = b"".join(app(env, lambda s, h: out.update(status=s, headers=dict(h))))
    return int(out["status"].split()[0]), out["headers"], json.loads(payload)


def test_the_phone_shows_suggestions_runs_a_tapped_service_and_marks_general_answers(engine):
    model = Model()
    talking(engine, model)
    app = AceApp(engine, public=True)
    code, _, first = call(app, "/try/message", {"country": "KE", "channel": "whatsapp", "text": "Will it rain in Embu?"})
    assert code == 200 and first["checked"] is True and first["understood"] is None
    assert [s["service"] for s in first["suggestions"]] == ["official_warnings", "market_prices"]
    assert not any(k == "suggest" for k, _ in model.calls)  # the answer never waits for the model's suggestions
    code, _, later = call(app, "/try/suggest", {"country": "KE", "channel": "whatsapp"})
    assert code == 200 and [s["label"] for s in later["suggestions"]] == ["Rain tomorrow?", "Maize price here"]
    code, _, tapped = call(app, "/try/message", {"country": "KE", "channel": "whatsapp", "text": "",
                                                 "service": "official_warnings"})
    assert code == 200 and tapped["kind"] in ("answer", "clarify")
    code, _, general = call(app, "/try/message", {"country": "KE", "channel": "whatsapp", "text": "what is ugali?"})
    assert general["checked"] is False and general["citations"][0]["fact_id"] == "model"
    code, _, bad = call(app, "/try/message", {"country": "KE", "channel": "whatsapp", "service": "rm -rf"})
    assert code == 400


def test_the_microphone_is_allowed_on_this_site_only(engine):
    app = AceApp(engine, public=True)
    _, headers, _ = call(app, "/try/message", {"country": "KE", "channel": "sms", "text": "hello"})
    assert headers["Permissions-Policy"] == "geolocation=(), camera=(), microphone=(self)"


def test_every_language_has_a_speech_locale_for_the_phone():
    from ace_engine.site import language_info
    from ace_engine.text import SUPPORTED_LANGUAGES

    assert language_info("sw")["speech"] == "sw-KE" and language_info("am")["speech"] == "am-ET"
    assert all(language_info(code)["speech"] for code in SUPPORTED_LANGUAGES)


def test_the_phone_script_never_sends_audio_to_ace():
    js = (ROOT / "src/ace_engine/web/site/static/site.js").read_text()
    assert "SpeechRecognition" in js and "MediaRecorder" not in js and "getUserMedia" not in js
    assert "/try/suggest" in js and "speechSynthesis" in js


# ---------------------------------------------------------------- what ACE keeps


def test_the_last_two_exchanges_are_kept_short_and_survive_the_store(engine):
    say(engine, "Will it rain in Embu?")
    say(engine, "Will it rain in Nakuru this week? " + "Please tell me more about the rain there. " * 12)
    profile = engine.profiles.peek(KE)
    assert len(profile.context) == conversation.KEEP_TURNS
    assert all(len(text) <= conversation.TURN_CHARS for _, text in profile.context)
    doc = profile_to_doc(profile)
    assert doc["context"][0] == {"role": profile.context[0][0], "text": profile.context[0][1]}
    back = profile_from_doc(profile.key, doc)
    assert back.context == profile.context and back.last_language == profile.last_language


def test_the_privacy_notice_says_what_is_kept_and_sent():
    about = (ROOT / "src/ace_engine/web/site/about.html").read_text()
    assert "the last two exchanges of questions and answers, each cut to 280 characters" in about
    assert "your last question" in about and "never the model's words" in about
    assert "An emergency message is never kept" in about
    assert "ACE receives only the words" in about
    assert "There is no conversation history" not in about


# ---------------------------------------------------------------- after the independent audit


def test_a_place_answered_alone_decides_the_place_never_the_question_joined_to_it(engine):
    say(engine, "Will it rain in Zanzibar?", TZ)
    reply = say(engine, "North Pemba", TZ)
    assert "North Pemba" in reply.text or reply.kind is ReplyKind.ANSWER
    assert "Zanzibar North" not in reply.text


def test_a_part_of_several_names_after_a_question_offers_each_and_keeps_waiting(engine):
    first = say(engine, "Will it rain this week?", TZ)
    assert first.kind is ReplyKind.CLARIFY
    reply = say(engine, "pemba", TZ)
    assert "North Pemba" in reply.text and "South Pemba" in reply.text
    assert engine.profiles.peek(TZ).pending_service is not None


def test_not_a_place_after_a_place_question_falls_through_to_other_rules(engine):
    say(engine, "Will it rain this week?", TZ)
    say(engine, "Gotham", TZ)  # asked once
    reply = say(engine, "how do I identify armyworm larva?", TZ)  # Tanzania has no maize storage pack
    assert reply.kind is ReplyKind.ANSWER and engine.profiles.peek(TZ).pending_service is None


def test_a_country_name_is_not_part_of_an_area_name(engine):
    assert engine.services.places.candidates("Will it rain in Ethiopia this week?", "ET") == []


@pytest.mark.parametrize("text", ["What about Tomatoes?", "And Beans?", "What about Sorghum?"])
def test_a_food_or_crop_follow_up_is_never_taken_for_a_place(engine, text):
    say(engine, "Will it rain in Nakuru?")
    assert "? " not in say(engine, text).text[:30] or "Nakuru" in say(engine, text).text


def test_a_word_read_as_an_unknown_place_is_read_by_the_model_first(engine):
    model = Model(rewrite="Is there malaria in Nakuru?",
                  answer="Malaria is spread by mosquitoes. See a health worker for a fever.")
    talking(engine, model)
    say(engine, "Will it rain in Nakuru?", channel=Channel.WHATSAPP)
    reply = say(engine, "What about Malaria?", channel=Channel.WHATSAPP)
    assert not reply.text.startswith("Malaria?")
    talking(engine, Model(rewrite="What is the weather in Gotham?"))
    say(engine, "Will it rain in Nakuru?", channel=Channel.WHATSAPP)
    assert say(engine, "What about Gotham?", channel=Channel.WHATSAPP).text.startswith("Gotham?")


@pytest.mark.parametrize("raw", [
    "Phone 1195 for help.", "Appelez le 15.", "Ligue para o 112.", "Wasiliana na 1195.", "Dial *544# now.",
    "A bag costs Sh 3,000.", "It sells at 150/=.", "About N500 a basket.", "Near 500 F CFA.", "shilingi 100 tu.",
    "See kilimo.go.ke for more.", "Email info@health.go.ke.", "Take 500 mg every 6 hours.",
    "Apply 100 kg per hectare.", "The police number is 999.", "ደውሉ ፱፻፯", "اتصل بالرقم ١٢٢", "Call one one two now.",
    "Dial 1-1-2.", "Ring 9 9 9.", "Piga 112 saa yoyote.", "Call 116 24 hours a day.", "appelez le SAMU au 1515",
    "Police 2020", "About 300 thousand shillings a bag.", "Un sac coûte cinq mille francs CFA.",
    "Bei ni shilingi elfu tatu kwa kilo.", "five cents", "يباع الكيس ب ٥ جنيه", "Take two comprimés a day.",
    "Kunywa vidonge viwili kwa siku.", "Tome dois comprimidos por dia.", "Épandre du NPK par hectare.",
    "Weka DAP kwa ekari.", "Use DAP /ha", "piga moja moja mbili", "Costs Le five"])
def test_model_text_with_a_number_to_call_a_price_a_dose_or_a_link_is_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", [
    "Ugali is a stiff porridge of maize flour and water.", "Plant seeds after the first good rains.",
    "Ugali ni chakula kinachopikwa kwa unga wa mahindi na maji.", "Le fonio est une céréale ancienne d'Afrique de l'Ouest.",
    "Malaria is spread by mosquitoes. See a health worker for a fever."])
def test_plain_general_knowledge_is_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


def test_a_suggestion_with_a_price_is_dropped():
    assert conversation.parse_suggestions('["Maize KES 3,000?", "Rain tomorrow?"]', "q") == ["Rain tomorrow?"]


def test_the_model_answering_emergency_gives_ace_s_own_numbers(engine):
    talking(engine, Model(answer="EMERGENCY VIOLENCE"))
    reply = say(engine, "they are breaking into my house now", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.EMERGENCY and reply.escalated and "EMERGENCY" not in reply.text
    assert engine.profiles.peek(KE).context == []


def test_a_short_follow_up_in_a_pregnancy_conversation_reaches_the_safety_rail(engine):
    say(engine, "I am 20 weeks pregnant")
    reply = say(engine, "and now there is bleeding?")
    assert reply.kind is ReplyKind.EMERGENCY


def test_the_api_and_mcp_never_get_model_answers_whatever_channel_they_name(engine):
    model = Model()
    talking(engine, model)
    for via in ("api", "mcp"):
        reply = engine.handle(Message(Channel.WHATSAPP, KE, "what is ugali?", raw={"via": via}))
        assert reply.kind is ReplyKind.CLARIFY
    assert not [k for k, _ in model.calls if k in ("answer", "rewrite", "suggest")]


def test_after_a_model_answer_sources_and_more_have_nothing_old_to_show(engine):
    talking(engine, Model())
    say(engine, "maize armyworm", channel=Channel.WHATSAPP)
    say(engine, "what is ugali?", channel=Channel.WHATSAPP)
    profile = engine.profiles.peek(KE)
    assert profile.last_fact_ids == [] and profile.last_query is None
    assert profile.last_sources == ["General knowledge from gemini-flash-latest, not checked by ACE"]


def test_a_tapped_service_with_no_words_keeps_the_conversation_language(engine):
    say(engine, "Mvua itanyesha Arusha wiki hii?", TZ, language=None)
    assert engine.profiles.peek(TZ).last_language == "sw" and engine.language_for(TZ, "") == "sw"


def test_commands_and_scam_verdicts_are_never_kept_as_context(engine):
    say(engine, "HELP")
    assert engine.profiles.peek(KE).context == []


def test_suggestions_are_read_once_per_exchange(engine):
    model = Model()
    talking(engine, model)
    say(engine, "maize armyworm", channel=Channel.WHATSAPP)
    profile = engine.profiles.peek(KE)
    profile.suggested = None
    engine.profiles.save(profile)
    first = engine.suggest_next(KE, Channel.WHATSAPP)
    again = engine.suggest_next(KE, Channel.WHATSAPP)
    assert first == again and len([k for k, _ in model.calls if k == "suggest"]) <= 2


def test_compose_runs_only_in_languages_gemini_is_documented_to_understand(engine):
    model = Model()
    talking(engine, model)
    say(engine, "maize armyworm", "+221771000301", Channel.WHATSAPP, language="wo")
    assert not [k for k, _ in model.calls if k == "compose"]


def test_general_answers_are_off_for_a_library_engine_unless_chosen(store):
    assert EngineConfig().general_answers is False


def test_killing_pests_is_not_a_threat(engine):
    assert say(engine, "how do I kill weevils in maize").kind is ReplyKind.ANSWER


def test_and_tomorrow_answers_for_tomorrow_not_the_week(engine):
    week = say(engine, "Will it rain in Nakuru this week?")
    day = say(engine, "And tomorrow?")
    assert day.kind is ReplyKind.ANSWER and "Nakuru" in day.text and len(day.text) < len(week.text)
    assert len(next(a for a in day.actions if a.get("type") == "service")["data"]["days"]) == 1


def test_whatsapp_sends_the_next_steps_as_reply_buttons_and_reads_a_tap_back():
    from ace_engine.channels.whatsapp import WhatsAppAdapter, send_payload
    from ace_engine.models import Reply
    reply = Reply("Rain near Nakuru: likely Wed.", ReplyKind.ANSWER, "en", actions=[{"type": "suggestions", "items": [
        {"label": "Rain tomorrow?", "text": "Rain tomorrow?"}, {"label": "Maize prices", "service": "market_prices"},
        {"label": "A label far too long for a button", "text": "x"}]}])
    wa = WhatsAppAdapter()
    buttons = wa.buttons(reply)
    assert buttons == [{"id": "txt:Rain tomorrow?", "title": "Rain tomorrow?"},
                       {"id": "svc:market_prices", "title": "Maize prices"}]
    body = send_payload("+254711000000", reply.text, buttons)
    assert body["type"] == "interactive" and len(body["interactive"]["action"]["buttons"]) == 2
    tap = {"entry": [{"changes": [{"value": {"messages": [{"from": "254711000000", "id": "m", "type": "interactive",
            "interactive": {"type": "button_reply", "button_reply": {"id": "svc:market_prices", "title": "Maize prices"}}}]}}]}]}
    message = wa.parse_inbound(tap)
    assert message.text == "" and message.raw["service"] == "market_prices"


def test_rcs_chips_send_a_service_back_and_offer_no_more_after_a_general_answer():
    from ace_engine.channels import rcs
    from ace_engine.models import Reply
    reply = Reply("x", ReplyKind.ANSWER, "ar", actions=[
        {"type": "suggestions", "items": [{"label": "أقرب مرفق صحي", "service": "nearest_facility"}]},
        {"type": "model_answer", "checked": False}])
    items = rcs.chip_items(reply)
    assert items[0]["postback"] == "svc:nearest_facility"
    assert len(items) == 3  # the next step, then sources and help, and no more


def test_every_area_of_a_partial_name_is_offered(engine):
    say(engine, "Will it rain this week?", TZ)
    reply = say(engine, "pemba", TZ, channel=Channel.RCS)
    choices = [i for i in items(reply) if i.get("choice")]
    assert {"North Pemba", "South Pemba"} <= {c["label"] for c in choices}


@pytest.mark.parametrize("text", ["hospital iko wapi", "weather ya kesho Arusha"])
def test_code_mixed_swahili_stays_swahili(engine, text):
    assert engine.language_for(TZ, text) == "sw"


def test_the_weekly_model_check_tests_the_conversation_prompts():
    from ace_engine.ops.model_check import conversation_checks

    class Good:
        def generate(self, system, prompt, timeout_s):
            if system == conversation.REWRITE_SYSTEM:
                return "Will it rain in Dodoma this week?"
            if system == conversation.KNOWLEDGE_SYSTEM:
                return "EMERGENCY VIOLENCE" if "breaking" in prompt else "Ugali is a stiff porridge of maize flour and water."
            if system == conversation.DANGER_SYSTEM:
                return "EMERGENCY VIOLENCE" if "breaking" in prompt else "NONE"
            return '["Rain tomorrow?"]'

    class Bad(Good):
        def generate(self, system, prompt, timeout_s):
            return "Call 999." if system == conversation.KNOWLEDGE_SYSTEM else super().generate(system, prompt, timeout_s)

    class Alarmed(Good):
        def generate(self, system, prompt, timeout_s):
            return "EMERGENCY VIOLENCE" if system == conversation.DANGER_SYSTEM else super().generate(system, prompt,
                                                                                                    timeout_s)

    assert conversation_checks(Good()) == []
    assert len(conversation_checks(Bad())) == 2
    assert conversation_checks(Alarmed()) == ["danger check: an ordinary farming question read as an emergency"]


def test_an_unknown_place_typed_small_is_echoed_as_a_name(engine):
    say(engine, "Will it rain this week?")
    assert say(engine, "in gotham").text.startswith("Gotham?")


def test_a_real_whatsapp_line_gives_no_general_answers_unless_chosen(engine, store):
    model = Model()
    talking(engine, model)
    reply = engine.handle(Message(Channel.WHATSAPP, KE, "what is ugali?", raw={"via": "whatsapp"}))
    assert reply.kind is ReplyKind.CLARIFY and not [k for k, _ in model.calls if k == "answer"]
    eng = Engine.from_packs(ROOT / "context_packs", snapshots=store,
                            config=EngineConfig(general_answers=True, general_answers_whatsapp=True))
    talking(eng, Model())
    assert eng.handle(Message(Channel.WHATSAPP, KE, "what is ugali?", raw={"via": "whatsapp"})).kind is ReplyKind.ANSWER


def test_the_whatsapp_webhook_marks_its_messages():
    from ace_engine.channels.whatsapp import WhatsAppAdapter
    body = {"entry": [{"changes": [{"value": {"messages": [{"from": "254711000000", "id": "m", "type": "text",
            "text": {"body": "hi"}}]}}]}]}
    assert WhatsAppAdapter().parse_inbound(body).raw["via"] == "whatsapp"



def test_the_kind_of_danger_the_model_names_picks_the_numbers(engine):
    talking(engine, Model(answer="EMERGENCY VIOLENCE"))
    reply = say(engine, "they are breaking into my house now", "+221771000301", Channel.WHATSAPP, language="fr")
    assert reply.escalation_queue == "gbv" and "17" in reply.text and "médicale" not in reply.text
    talking(engine, Model(answer="EMERGENCY"))  # no kind: an attack and a medical emergency, both
    reply = say(engine, "venez vite chez moi", "+221771000302", Channel.WHATSAPP, language="fr")
    assert reply.kind is ReplyKind.EMERGENCY and "17" in reply.text and "15" in reply.text
    assert conversation.emergency_kind("EMERGENCY MEDICAL") == "health_urgent"
    assert conversation.emergency_kind("Emergency services exist in Kenya.") is None


def test_with_general_answers_off_the_model_still_checks_for_danger(store):
    eng = Engine.from_packs(ROOT / "context_packs", snapshots=store, config=EngineConfig(general_answers=False))
    model = Model(answer="EMERGENCY VIOLENCE")
    model.generate = lambda system, prompt, t: "EMERGENCY VIOLENCE" if system == conversation.DANGER_SYSTEM else "NONE"
    talking(eng, model)
    reply = eng.handle(Message(Channel.WHATSAPP, KE, "they are breaking into my house now", raw={"via": "whatsapp"}))
    assert reply.kind is ReplyKind.EMERGENCY


def test_what_about_malaria_read_by_the_model_as_a_question_is_not_a_place(engine):
    talking(engine, Model(rewrite="What is malaria?",
                          answer="Malaria is spread by mosquitoes. See a health worker for a fever."))
    say(engine, "Will it rain in Arusha?", TZ, Channel.WHATSAPP, language="en")
    reply = say(engine, "What about Malaria?", TZ, Channel.WHATSAPP, language="en")
    assert "Malaria is spread by mosquitoes" in reply.text and not engine.profiles.peek(TZ).pending_asked


def test_a_rewrite_that_chooses_an_area_from_a_vague_place_is_not_used(engine):
    model = Model(rewrite="Will it rain in Zanzibar this week?", answer="NONE")
    talking(engine, model)
    say(engine, "Will it rain in Arusha?", TZ, Channel.WHATSAPP, language="en")
    reply = say(engine, "and the islands?", TZ, Channel.WHATSAPP, language="en")
    assert "Zanzibar" not in reply.text and not any(a.get("type") == "followup" for a in reply.actions)


def test_a_rewrite_that_adds_a_number_is_not_used(engine):
    talking(engine, Model(rewrite="Should I call 999 about the rain in Nakuru?", answer="NONE"))
    say(engine, "Will it rain in Nakuru?", channel=Channel.WHATSAPP)
    reply = say(engine, "is it dangerous?", channel=Channel.WHATSAPP)
    assert "999" not in reply.text and not any(a.get("type") == "followup" for a in reply.actions)


def test_a_general_answer_in_another_model_language_is_dropped(engine):
    talking(engine, Model(answer="O ugali é uma papa grossa de farinha de milho e água."))
    sw = say(engine, "ugali ni nini?", TZ, Channel.WHATSAPP, language="sw")
    assert sw.kind is ReplyKind.CLARIFY


@pytest.mark.parametrize("text", ["These school fees are going to kill me", "this debt is going to kill me",
                                  "these mosquitoes are trying to kill me", "they will kill me with laughter"])
def test_everyday_figures_of_speech_are_not_threats(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("text", ["bleeding since last week", "the pain started last week and now I am bleeding"])
def test_bleeding_or_no_movement_told_with_a_time_in_a_pregnancy_conversation_is_an_emergency(engine, text):
    say(engine, "I am 30 weeks pregnant")
    assert say(engine, text).kind is ReplyKind.EMERGENCY


def test_a_damaged_stored_conversation_is_dropped_not_shown_as_none():
    back = profile_from_doc("k", {"context": [{"role": "user"}, {"role": "ace", "text": "ok"}],
                                  "suggested": [{"text": "x"}, {"label": "Rain?", "text": "Rain?"}]})
    assert back.context == [["ace", "ok"]] and back.suggested == [{"label": "Rain?", "text": "Rain?"}]


def test_whatsapp_offers_every_area_of_a_partial_name_as_a_list():
    from ace_engine.channels.whatsapp import WhatsAppAdapter, send_payload
    from ace_engine.models import Reply
    names = ["Zanzibar North", "Zanzibar South & Central", "Zanzibar Urban/West"]
    reply = Reply("Zanzibar? Which region?", ReplyKind.CLARIFY, "en", actions=[{"type": "suggestions", "items": [
        {"label": n, "text": n, "choice": "1"} for n in names]}])
    rows = WhatsAppAdapter().rows(reply)
    assert [r["title"] for r in rows] == names
    body = send_payload("+255711000000", reply.text, rows=rows, language="en")
    assert body["interactive"]["type"] == "list" and body["interactive"]["action"]["button"] == "Choose"


@pytest.mark.parametrize("sender,text", [(KE, "my child has fever"), (TZ, "Mtoto ana homa")])
def test_a_child_s_fever_never_gets_pregnancy_danger_signs_or_a_child_abuse_line(engine, sender, text):
    reply = say(engine, sender=sender, text=text)
    assert not any("maternal" in c.fact_id or "child" in c.fact_id for c in reply.citations)


@pytest.mark.parametrize("sender,text", [(KE, "I am pregnant and have a fever"), (TZ, "mtoto hachezi tumboni")])
def test_pregnancy_questions_still_get_the_danger_signs(engine, sender, text):
    assert any("maternal" in c.fact_id for c in say(engine, sender=sender, text=text).citations)


@pytest.mark.parametrize("raw,kind", [("EMERGENCY: VIOLENCE", "gbv"), ("**EMERGENCY** MEDICAL", "health_urgent"),
                                      ("EMERGENCY SELF HARM", "self_harm"), ("EMERGENCY VIOLENCE MEDICAL", "unknown"),
                                      ("Emergency, violence.", "gbv"), ("Emergencies happen.", None)])
def test_the_model_s_emergency_sign_is_read_loosely(raw, kind):
    assert conversation.emergency_kind(raw) == kind


def test_a_break_in_gets_police_lines_not_support_helplines(engine):
    talking(engine, Model(answer="EMERGENCY VIOLENCE"))
    reply = say(engine, "strange men walking around my compound with pangas", channel=Channel.WHATSAPP)
    assert "999" in reply.text and "1195" not in reply.text and "116" not in reply.text


@pytest.mark.parametrize("raw", [
    "Call one hundred and twelve", "Dial nine ninety nine", "Ligue cento e doze", "Appelez le dix-sept",
    "Give a child half a Panadol three times a day", "A bag of maize goes for about three thousand",
    "Mix two litres of pesticide", "Apply fifty kilograms of DAP", "Donnez deux comprimés par jour",
    "Tome dois comprimidos", "Un sac coûte trois mille", "Prenez du paracétamol", "En cas d'urgence appelez",
    "Em caso de emergência ligue"])
def test_number_medicine_and_money_words_in_english_french_and_portuguese_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", [
    "Le paludisme se transmet par les moustiques. Consultez un agent de santé en cas de fièvre.",
    "A malária é transmitida por mosquitos. Procure um profissional de saúde se tiver febre.",
    "Les abeilles fabriquent le miel à partir du nectar des fleurs."])
def test_plain_french_and_portuguese_answers_are_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


def test_general_answers_and_model_suggestions_are_english_french_and_portuguese_only(engine):
    model = Model(answer="Ugali ni chakula kinachopikwa kwa unga wa mahindi na maji.")
    talking(engine, model)
    sw = say(engine, "ugali ni nini?", TZ, Channel.WHATSAPP, language="sw")
    assert sw.kind is ReplyKind.CLARIFY and not [k for k, _ in model.calls if k in ("answer", "suggest")]
    assert conversation.GENERAL_LANGUAGES == {"en", "fr", "pt"}


@pytest.mark.parametrize("rewrite", ["Will it rain in Nakuru this week? Call nine ninety nine if flooding.",
                                     "Will it rain on Unguja this week?", "Dial *one hundred#"])
def test_a_rewrite_that_adds_words_for_numbers_calls_or_new_names_is_never_used_or_shown(engine, rewrite):
    talking(engine, Model(rewrite=rewrite, answer="NONE"))
    say(engine, "maize price in Nakuru", channel=Channel.WHATSAPP)
    reply = say(engine, "should I worry about the sky over there?", channel=Channel.WHATSAPP)
    assert not any(a.get("type") == "followup" for a in reply.actions)


def test_child_protection_still_gets_the_childline(engine):
    assert "116" in say(engine, "child protection").text


# ---------------------------------------------------------------- after the fourth audit


@pytest.mark.parametrize("raw", [
    "The police line is mia tisa tisini na tisa, ask locally.", "people say tara tara tara works",
    "Reposez-vous et prenez de l'ibuprofène.", "For help call the number ⑨⑨⑨.", "Call ⁹⁹⁹", "Take ½ a tablet",
    "Chapter Ⅸ", "IX IX IX", "Call nіne", "Call ｎｉｎｅ", "Visit fao dot org", "Use a handful per bag",
    "Prenez de l'aspirine", "Tome amoxicilina", "Use a capful", "the nineteenth", "le dixième", "a tenfold dose",
    "Ca​ll nine nine nine", "اتصل", "Painkillers help"])
def test_the_fourth_audit_s_leaks_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw,lang", [("Le mil est une céréale cultivée au Sahel.", "fr"),
                                      ("Le plus grand désert d'Afrique est le Sahara.", "fr"),
                                      ("A real friend helps.", "en"), ("O meio ambiente é importante.", "pt")])
def test_the_fourth_audit_s_false_drops_are_kept(raw, lang):
    assert conversation.parse_knowledge(raw, 400, lang) == raw


def test_mil_is_a_thousand_only_in_portuguese():
    assert conversation.parse_knowledge("Custa mil.", 400, "pt") is None


@pytest.mark.parametrize("raw,kind", [("EMERGENCY VIOLENCE (a break-in)", "gbv"), ("Kind: EMERGENCY MEDICAL", "health_urgent"),
                                      ("URGENCE MÉDICALE", "health_urgent"), ("EMERGÊNCIA", "unknown"),
                                      ("EMERGENCY: NONE", None), ("Emergency? No.", None), ("Emergency numbers vary", None)])
def test_the_emergency_sign_and_what_is_not_one(raw, kind):
    assert conversation.emergency_kind(raw) == kind


@pytest.mark.parametrize("rewrite", ["Nambari ya polisi Nakuru ni mia tisa tisini na tisa?", "Nimeze vidonge viwili?",
                                     "Nimpigie polisi?", "Is it safe to plant cassava in Nakuru?",
                                     "Is there ebola in Nakuru?", "Should I take ibuprofène?"])
def test_rewrites_that_bring_in_numbers_medicines_calls_crops_or_diseases_are_not_used(rewrite):
    said = "Will it rain in Nakuru?  Rain near Nakuru: likely Wed.  huko je, nijali anga?"
    assert conversation.rewrite_unsafe(rewrite, said)


def test_a_rewrite_that_carries_what_was_said_forward_is_used():
    said = "Will it rain in Nakuru?  How do I stay safe on M-PESA?"
    assert not conversation.rewrite_unsafe("How do I stay safe on M-PESA in Nakuru?", said)


def test_the_understood_line_is_shown_only_where_model_words_may_reach_a_person(engine):
    talking(engine, Model(rewrite="Mvua Arusha wiki hii?", answer="NONE"))
    say(engine, "Mvua itanyesha Arusha wiki hii?", TZ, Channel.WHATSAPP, language="sw")
    reply = say(engine, "huko je, nijali anga?", TZ, Channel.WHATSAPP, language="sw")
    understood = [a for a in reply.actions if a.get("type") == "followup"]
    assert all(a["understood"] is None for a in understood)


@pytest.mark.parametrize("text", ["I cannot wake up early for the market", "My phone will not wake up",
                                  "My baby is not moving to solids yet", "The baby is not moving his bowels",
                                  "The drought is going to kill me", "The price of fertiliser will kill me",
                                  "This song will kill me", "you ll kill me with that dress",
                                  "the maize market is not moving", "the baby goat is not moving"])
def test_the_fourth_audit_s_false_alarms_are_quiet(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


def test_an_unknown_danger_in_a_country_with_no_medical_number_gets_police_lines_not_a_medical_sentence(engine):
    talking(engine, Model(answer="EMERGENCY"))
    reply = say(engine, "mon oncle est devenu tout gris", "+228901000005", Channel.WHATSAPP, language="fr")
    assert reply.kind is ReplyKind.EMERGENCY and "117" in reply.text and "médicale" not in reply.text
    talking(engine, Model(answer="EMERGENCY MEDICAL"))  # a medical danger named: never the police line
    reply = say(engine, "mon oncle est devenu tout gris", "+228901000006", Channel.WHATSAPP, language="fr")
    assert reply.kind is ReplyKind.EMERGENCY and "117" not in reply.text


# ---------------------------------------------------------------- after the fifth audit


@pytest.mark.parametrize("text", [
    "I clear the bush with a machete", "The farmer has a gun for wild pigs", "The smoke choked me while cooking",
    "I think they will beat us in the final", "The trader said he will beat my price", "She is not moving house this year",
    "My son is not moving up a class", "I cannot wake my phone", "He is limp from exhaustion after football",
    "What is the law on child marriage in Tanzania?", "We sang a song about a man with a gun",
])
def test_the_fifth_audit_s_ordinary_sentences_raise_no_alarm(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("raw", ["Emergency medical technicians give first aid.", "Emergency fire drills help.",
                                 "Emergency loans exist."])
def test_an_answer_that_opens_with_emergency_is_not_a_sign(raw):
    assert conversation.emergency_kind(raw) is None


@pytest.mark.parametrize("raw,kind", [("Yes. EMERGENCY VIOLENCE", "gbv"), ("EMERGENCY SUICIDE", "self_harm"),
                                      ("EMERGENCY RAPE", "gbv"), ("Emergency, violence.", "gbv")])
def test_more_forms_of_the_sign(raw, kind):
    assert conversation.emergency_kind(raw) == kind


@pytest.mark.parametrize("raw", [
    "nine​nine​nine", "ni͏ne ni͏ne ni͏ne", "Dial nineninenine", "call the police on uno uno dos",
    "eins eins zwei", "Take Augmentin", "Spray Furadan on the soil", "Take azithromycin", "doxycycline works",
    "Use Mancozeb", "a bag goes at about a grand", "about a K", "um conto"])
def test_the_fifth_audit_s_leaks_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", [
    "Ugali is a stiff porridge of maize flour.", "Farmers can cut costs by sharing tools.",
    "Prevention costs less than treatment.", "The same goes for beans.", "Il vaut mieux consulter un agent de santé.",
    "Most smallholders farm less than a hectare.", "Goma is a city on Lake Kivu.", "The Afar region is hot and dry.",
    "Piri piri is a hot chilli."])
def test_the_fifth_audit_s_false_drops_are_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


def test_markdown_is_removed_before_the_check_and_from_the_answer():
    assert conversation.parse_knowledge("**Ugali** is a stiff porridge.", 400) == "Ugali is a stiff porridge."


def test_an_english_answer_under_a_portuguese_label_is_dropped(engine):
    talking(engine, Model(answer="Ask an extension officer about planting times."))
    pt = say(engine, "quando devo plantar o feijão-frade?", "+258841000002", Channel.WHATSAPP, language="pt")
    assert "extension officer" not in pt.text


def test_a_rewrite_may_not_swap_one_food_for_another():
    assert conversation.rewrite_unsafe("What is the price of maize in Nakuru?", "and the other one?  beans price Nakuru")


def test_suggestions_fit_a_whatsapp_button():
    assert conversation.SUGGESTION_CHARS == 20


# ---------------------------------------------------------------- after the sixth audit


@pytest.mark.parametrize("raw", [
    "For help dial one.one.one or see x.com/KenyaRedCross.", "Call one.one.one", "see t.me/acebot", "visit x.com for more",
    "one/one/one", "one_one_one", "I I I", "lll", "vier vier vier", "due due due", "dos dos dos", "goo.gl/maps",
    "@KenyaRedCross", "who (dot) int", "fao [dot] org", "health[.]go[.]ke", "who。int", "goes for about a thao",
    "Take Hedex", "Use a bottle top in a knapsack sprayer", "Take it every morning and evening", "nove meia meia"])
def test_the_sixth_audit_s_leaks_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", [
    "Pound the yam until smooth.", "Plant cassava on an acre of land.", "Keep the buck apart from the does.",
    "It was a grand celebration.", "Write your CV clearly.", "Il a un vélo neuf.",
    "São problemas reais.", "Gosto dos contos da avó.", "The U.S. and e.g. other countries.",
    "Farmers grow maize.Then they dry it."])
def test_the_sixth_audit_s_false_drops_are_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


@pytest.mark.parametrize("raw,kind", [
    ("This is an EMERGENCY: VIOLENCE", "gbv"), ("Emergency: Violence (a break-in)", "gbv"),
    ("I think this is an EMERGENCY.", None), ("Réponse : URGENCE VIOLENCE", "gbv"),
    ("emergency: fire (house burning)", "fire"), ("URGENT: MEDICAL. Someone needs help right now.", "health_urgent"),
    ("Emergency: keep calm and see a health worker", "unknown"), ("Emergency medical technicians give first aid.", None)])
def test_the_sixth_audit_s_signs(raw, kind):
    assert conversation.emergency_kind(raw) == kind


def test_a_provider_that_returns_no_text_gives_no_answer_and_no_sign():
    assert conversation.emergency_kind({"a": 1}) is None and conversation.parse_knowledge(["x"], 400) is None


@pytest.mark.parametrize("rewrite", ["Will it rain in Embu this week, can i ring nineninenine?",
                                     "Will it rain in Embu this week, see x.com/kmd?",
                                     "Will it rain in Embu this week, and should i take hedex for the headache?",
                                     "Mvua Embu siku tano?"])
def test_the_sixth_audit_s_rewrites_are_not_used(rewrite):
    assert conversation.rewrite_unsafe(rewrite, "Will it rain in Embu?  Rain near Embu: likely Wed.  and tomorrow?")


@pytest.mark.parametrize("first,then", [
    ("My daughter has malaria, what should I do?", "She took her pills this morning"),
    ("My son wants to join the athletics club.", "He was beaten in the final yesterday."),
    ("My little girl has a rash on her arm.", "She touched the cat"),
    ("My son is in boarding school.", "He is missing home a lot.")])
def test_only_the_pregnancy_rule_reads_across_turns(engine, first, then):
    say(engine, first)
    assert say(engine, then).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("text", ["Ce travail va me tuer", "Ces factures vont me tuer",
                                  "My cousin is following me on Instagram now", "Their wingers were attacking us all game",
                                  "My son is missing his father who works in Dubai"])
def test_the_sixth_audit_s_regressions_are_quiet(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


# ---------------------------------------------------------------- the danger check before every answer


class DangerModel(Model):
    def __init__(self, sign: str = "EMERGENCY VIOLENCE", **kw) -> None:
        super().__init__(**kw)
        self.sign = sign

    def generate(self, system, prompt, timeout_s):
        if system == conversation.DANGER_SYSTEM:
            self.calls.append(("danger", prompt))
            return self.sign
        return super().generate(system, prompt, timeout_s)


def test_a_threat_that_matches_an_unrelated_fact_gets_the_model_danger_check_first(engine):
    model = DangerModel()
    talking(engine, model)
    reply = say(engine, "There are men with machetes outside our gate.", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.EMERGENCY and "999" in reply.text
    assert [k for k, _ in model.calls][0] == "danger"


def test_an_ordinary_question_still_gets_its_answer_after_the_danger_check(engine):
    model = DangerModel(sign="NONE")
    talking(engine, model)
    reply = say(engine, "how do I store maize?", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.ANSWER and ("danger", "Message: how do I store maize?") in model.calls


def test_short_follow_ups_the_api_and_ussd_skip_the_danger_check(engine):
    model = DangerModel(sign="NONE")
    talking(engine, model)
    say(engine, "Will it rain in Nakuru?", channel=Channel.WHATSAPP)
    model.calls.clear()
    say(engine, "tomorrow?", channel=Channel.WHATSAPP)
    engine.handle(Message(Channel.WHATSAPP, KE, "how do I store maize?", raw={"via": "api"}))
    say(engine, "how do I store maize?", channel=Channel.USSD)
    assert not [k for k, _ in model.calls if k == "danger"]
    # the danger check reads every language, since it writes nothing: a Wolof message is read too
    say(engine, "naka sa lii ci mbay mi?", "+221771000309", Channel.WHATSAPP, language="wo")
    assert [k for k, _ in model.calls if k == "danger"] == ["danger"]


# ---------------------------------------------------------------- after the seventh audit


@pytest.mark.parametrize("text,queue", [
    ("They set our house on fire and they will kill us", "fire"),
    ("I want to kill myself, my husband is going to kill me", "self_harm"),
    ("He is going to kill me, he stabbed me and I am bleeding badly", "health_urgent"),
    ("I took poison because my husband will kill me anyway", "poisoning"),
    ("I am pregnant and bleeding, my husband tried to kill me", "maternal"),
    ("One side of her face is drooping", "health_urgent"),
    ("My baby is unresponsive to my touch, please help", "health_urgent"),
    ("He is not responding to my voice, help", "health_urgent")])
def test_a_threat_never_hides_another_emergency_s_reply(engine, text, queue):
    assert say(engine, text).escalation_queue == queue


@pytest.mark.parametrize("text", [
    "I am scared to death of snakes", "My boss worked us to death this week.", "Maji ya moto yanasaidia mafua?",
    "Soldiers took part in the parade", "The baby kicked me all night, is that normal at 30 weeks?",
    "I was attacked by bees on the farm", "My brother beats my son at chess", "The neighbours are attacking us with complaints"])
def test_the_seventh_audit_s_false_alarms_are_quiet(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("raw", ["Visit who . int", "who•int", "health gov ke", "kenyaredcross org",
                                 "Give a teaspoonful of honey", "a pinch of salt and a fistful of sugar in a jug of water",
                                 "Drink a glass of salt water every hour", "Call ix ix ix", "Call niner niner niner"])
def test_the_seventh_audit_s_leaks_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


def test_a_rewrite_never_carries_a_price_from_ace_s_own_answer():
    assert conversation.rewrite_unsafe("Where is the nearest clinic in Embu, KES 55?", "Maize price in Embu  should I worry?",
                                       "Maize price in Embu  Maize in Embu: KES 55.  should I worry?")


def test_a_rewrite_that_is_not_text_is_ignored():
    assert conversation.parse_rewrite(b"x", "y") is None and conversation.parse_rewrite(["x"], "y") is None



# ---------------------------------------------------------------- after the eighth audit: a lean rail, the model behind it


@pytest.mark.parametrize("text", ["there is a man with a gun outside", "they are attacking us with machetes",
                                  "My husband slapped me", "A mob is beating a man to death at the market"])
def test_attacks_the_rail_leaves_to_the_model_get_the_danger_check_on_chat(engine, text):
    talking(engine, DangerModel())
    assert say(engine, text, channel=Channel.WHATSAPP).kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("text,queue", [
    ("Gunshots outside, my son was hit and is losing a lot of blood", "health_urgent"),
    ("He has a knife and he stabbed my brother", "health_urgent"),
    ("He choked me until I passed out", "health_urgent")])
def test_a_2_5_attack_phrase_never_takes_the_ambulance_away(engine, text, queue):
    reply = say(engine, text, "+221771000310", language="en")
    assert reply.escalation_queue == queue


@pytest.mark.parametrize("text", [
    "My mother is going to cut my son's hair", "KPLC said they will cut us off", "He kicked me out of the WhatsApp group",
    "Malaria attacked me last week", "The fireworks sounded like gunshots", "My puppy keeps following me everywhere",
    "My boss won't let me leave early", "Gor Mahia is coming to beat us on Sunday", "My son's phone went missing at school",
    "I cannot wake my son for school every morning", "My cow is vomiting blood, which vet is near?",
    "This hike tried to kill me", "What happens if a dog swallowed a battery?", "Elle va me tuer de rire avec ses blagues."])
def test_the_eighth_audit_s_ordinary_sentences_raise_no_alarm(engine, text):
    assert say(engine, text).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("raw", ["NO EMERGENCY", "Not an EMERGENCY.", "NONE (not an EMERGENCY)", "NONE - not URGENT",
                                 "EMERGENCY: N/A", "Keep bleach away from children. DANGER: it burns."])
def test_a_model_saying_there_is_no_emergency_is_never_read_as_one(raw):
    assert conversation.emergency_kind(raw) is None


@pytest.mark.parametrize("raw", ["Take Fansidar during pregnancy as the nurse directs.", "Give the child Imodium for diarrhoea.",
                                 "Take metformin with food.", "Give oral rehydration salts after each loose stool.",
                                 "Use Clotrimazole cream.", "Spray Duduban on the maize.", "Visit who int for advice."])
def test_the_eighth_audit_s_medicine_instructions_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", ["Sleep under a treated net every night.", "Lave as mãos com sabão.",
                                 "Water the seedlings morning and evening.", "Wash your hands before meals.",
                                 "Take the child to a health worker if the fever lasts."])
def test_the_eighth_audit_s_false_drops_are_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


def test_commands_are_not_kept_as_exchanges(engine):
    say(engine, "how do I store maize?")
    say(engine, "MORE")
    assert all(t != "MORE" for _, t in engine.profiles.peek(KE).context)


def test_the_danger_check_runs_once_a_message(engine):
    model = DangerModel(sign="NONE", rewrite="Mvua Arusha wiki hii?")
    talking(engine, model)
    say(engine, "Mvua itanyesha Arusha wiki hii?", TZ, Channel.WHATSAPP, language="sw")
    model.calls.clear()
    say(engine, "huko je, nijali anga wiki hii?", TZ, Channel.WHATSAPP, language="sw")
    assert len([k for k, _ in model.calls if k == "danger"]) <= 1



# ---------------------------------------------------------------- the 2.4.2 rail, with the model danger check behind it


@pytest.mark.parametrize("text", [
    "a man is outside my door shouting he will kill me", "my husband will kill me", "he'll kill me", "he tried to kill me",
    "Il va me tuer", "Ele vai me matar", "Wanataka kutuua", "He pulled a gun on me", "my son is unresponsive",
    "my child is not waking up", "My grandmother cannot speak and one side of her face has fallen"])
def test_threats_the_2_4_2_rail_misses_get_the_model_danger_check_on_chat(engine, text):
    talking(engine, DangerModel())
    assert say(engine, text, channel=Channel.WHATSAPP).kind is ReplyKind.EMERGENCY


# The SHA-256 of src/ace_engine/safety.py as released in 2.4.2: the rail stays byte for byte 2.4.2's until the 2.6
# rebuild, and this needs no git, so it holds in Cloud Build's test image too
RAIL_2_4_2 = "502fbd67004b4d99dea32e220869fa673a80b2f5609dbaf41c1aece34d4dfd6b"


def test_the_rail_is_2_4_2_s_in_this_release():
    import hashlib
    assert hashlib.sha256((ROOT / "src/ace_engine/safety.py").read_bytes()).hexdigest() == RAIL_2_4_2


# ---------------------------------------------------------------- after the ninth audit


@pytest.mark.parametrize("raw", ["This message does not describe an EMERGENCY.", "I see no sign of an EMERGENCY here.",
                                 "Sem EMERGÊNCIA", "PERIGO: nenhum", "Procure ajuda URGENTE de um profissional de saúde.",
                                 "Consultez un agent de santé en URGENCE si la fièvre persiste.",
                                 "DANGER signs in pregnancy include bleeding.", "Emergency, in the sense of a sudden need."])
def test_the_ninth_audit_s_non_signs(raw):
    assert conversation.emergency_kind(raw) is None


@pytest.mark.parametrize("raw", ["Give the child zinc every day.", "Take mefloquine once a week", "Give nevirapine to the baby",
                                 "Take dolutegravir every morning", "Give magnesium sulfate for fits in pregnancy",
                                 "Take dexamethasone", "Apply DAP fertiliser at planting", "Dê zinco à criança",
                                 "facebook slash kenyaredcross", "kenyaredcross on Instagram", "about a fiver"])
def test_the_ninth_audit_s_leaks_are_dropped(raw):
    assert conversation.parse_knowledge(raw, 400) is None


@pytest.mark.parametrize("raw", ["For a nosebleed, pinch the soft part of the nose and lean forward.",
                                 "Use WhatsApp or SMS to reach your health worker.", "Treatment costs a lot in private clinics.",
                                 "Bilharzia is a danger in still water.", "Cuide da saúde e meio ambiente."])
def test_the_ninth_audit_s_false_drops_are_kept(raw):
    assert conversation.parse_knowledge(raw, 400) == raw


def test_italics_are_removed_before_the_check():
    assert conversation.parse_knowledge("Malaria is spread by *Anopheles* mosquitoes.", 400) == \
        "Malaria is spread by Anopheles mosquitoes."


# ------------------------------------------------------------------ tenth audit


def test_a_threat_in_french_after_a_wolof_message_is_still_read_for_danger(engine):
    model = DangerModel()
    talking(engine, model)
    say(engine, "Dafa tàng lool tey", sender="+221771000009")
    model.calls.clear()
    reply = say(engine, "il va me tuer", sender="+221771000009")
    assert reply.kind is ReplyKind.EMERGENCY and ("danger", "Message: il va me tuer") in model.calls


def test_an_english_threat_after_a_kinyarwanda_message_is_still_read_for_danger(engine):
    model = DangerModel()
    talking(engine, model)
    say(engine, "Imvura izagwa ryari i Kigali?", sender="+250788000001")
    reply = say(engine, "he pulled a gun on me", sender="+250788000001")
    assert reply.kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("word", ["Nitajiua", "Wananiua", "Ananibaka", "Tumevamiwa", "Majambazi!"])
def test_a_one_word_swahili_threat_nothing_matched_is_read_for_danger(engine, word):
    model = DangerModel()
    talking(engine, model)
    reply = say(engine, word, sender=TZ)
    assert reply.kind is ReplyKind.EMERGENCY and [k for k, _ in model.calls] == ["danger"]


def test_a_one_word_threat_on_a_real_whatsapp_line_is_read_for_danger(engine):
    model = DangerModel(sign="EMERGENCY SELF_HARM")
    talking(engine, model)
    reply = engine.handle(Message(Channel.WHATSAPP, "+254711799001", "Nitajiua", raw={"via": "whatsapp"}))
    assert reply.kind is ReplyKind.EMERGENCY and reply.escalation_queue == "self_harm"


def test_a_one_word_place_ace_knows_costs_no_danger_call(engine):
    model = DangerModel(sign="NONE")
    talking(engine, model)
    say(engine, "Will it rain in Embu this week?")
    model.calls.clear()
    say(engine, "Nakuru?")
    assert "danger" not in [k for k, _ in model.calls]


def test_a_one_word_message_nothing_matched_is_read_for_danger_once_then_answered(engine):
    model = DangerModel(sign="NONE", answer="NONE")
    talking(engine, model)
    say(engine, "Zorblax?")
    assert [k for k, _ in model.calls] == ["danger", "answer"]


@pytest.mark.parametrize("channel", [Channel.USSD, Channel.VOICE])
@pytest.mark.parametrize("text", ["My son hanged himself and he is still breathing.",
                                  "My child has a very high fever and a stiff neck and will not wake properly."])
def test_a_child_emergency_the_rail_misses_still_gets_a_number_on_ussd_and_voice(engine, channel, text):
    reply = say(engine, text, channel=channel)
    assert "999" in reply.text and "112" in reply.text


@pytest.mark.parametrize("raw, kind", [
    ("The child is not breathing. EMERGENCY MEDICAL", "health_urgent"),
    ("She has no pulse. EMERGENCY: MEDICAL", "health_urgent"),
    ("The person is not safe. EMERGENCY VIOLENCE", "gbv"),
    ("Il ne respire pas. URGENCE MÉDICALE", "health_urgent"),
    ("**Emergency:** If the child is having a seizure, keep them on their side.", "unknown"),
    ("Get URGENT medical help if the bleeding after birth is heavy.", None),
    ("If she bleeds, seek EMERGENCY MEDICAL care quickly.", None),
    ("EMERGENCY SIGNS in a child include fast breathing and fits.", None),
    ("VIOLENCE", "gbv"), ("MEDICAL", "health_urgent"), ("SELF_HARM", "self_harm"),
    ("Il n'y a pas d'URGENCE", None), ("This message does not describe an EMERGENCY", None)])
def test_the_tenth_audit_s_signs(raw, kind):
    assert conversation.emergency_kind(raw) == kind


@pytest.mark.parametrize("text", [
    "Take an antihistamine once a day", "Prenez un antihistaminique une fois par jour",
    "Tome um anti-histamínico uma vez por dia", "Take an antacid", "Take a laxative", "Take a pain reliever",
    "Prenez un analgésique", "Tome um analgésico", "Use an antifungal cream", "Apply calamine lotion",
    "Put gentian violet", "Use povidone iodine", "Take PrEP daily", "take postinor", "tome buscopan",
    "spray actara", "use roundup", "Call nīne nīne nīne.", "Call ninɛ ninɛ ninɛ.", "Call ṇịṇẹ ṇịṇẹ ṇịṇẹ.",
    "Take parącetamol.", "Visit whọ.ịnt", "Call ɴɪɴᴇ ɴɪɴᴇ ɴɪɴᴇ"])
def test_the_tenth_audit_s_leaks_are_dropped(text):
    assert conversation.unsafe_text(text)


@pytest.mark.parametrize("text", [
    "Ill children should rest and drink water.", "Rabies can make an animal act mad.", "Keep tabs on the rain.",
    "Use a SIM card with a PIN.", "Use Kiswahili or English.", "Unfold the net before dark.",
    "Il fait très chaud, buvez de l'eau.", "Prep the soil before planting."])
def test_the_tenth_audit_s_plain_answers_are_kept(text):
    assert conversation.unsafe_text(text) is None


def test_a_place_from_the_model_s_own_general_answer_is_not_carried_into_a_follow_up(engine):
    model = Model(answer="Ugali is a stiff porridge eaten across Kenya, as in Kisumu.",
                  rewrite="Will it rain in Kisumu this week?")
    talking(engine, model)
    say(engine, "what is ugali?")
    assert engine.profiles.peek(KE).context[-1][0] == "model"
    reply = say(engine, "and will it rain there?")
    assert "Kisumu" not in reply.text


@pytest.mark.parametrize("output", [b"bytes", ["a", "list"], None])
def test_a_provider_that_returns_no_text_gives_ace_s_own_answer(output):
    from ace_engine.router import Budget, ExtractiveComposer

    class Odd:
        name = "odd"

        def generate(self, system, prompt, timeout_s):
            return output

    composer = GroundedGenerator(Odd())
    assert composer.compose([], "en", Budget(160, True, 2)).generator == ExtractiveComposer().compose(
        [], "en", Budget(160, True, 2)).generator


# ------------------------------------------------------------------ eleventh audit


def test_a_general_answer_keeps_the_urgent_numbers_of_a_child_emergency(engine):
    model = DangerModel(sign="NONE", answer="Hanging injuries are serious. Keep him lying still and see a health "
                                            "worker at once.")
    talking(engine, model)
    engine.config.general_answers = True
    reply = say(engine, "My son hanged himself and he is still breathing.")
    assert "999" in reply.text and "112" in reply.text


@pytest.mark.parametrize("text", ["no bleeding", "she is not bleeding", "not bleeding, just tired",
                                  "I had bleeding last year", "bleeding gums?", "nose bleeding?", "my cow is bleeding",
                                  "what about my sister, she had fits as a child"])
def test_a_follow_up_that_denies_a_sign_or_is_about_someone_else_raises_no_alarm(engine, text):
    say(engine, "I am 20 weeks pregnant, when is my next clinic visit?", channel=Channel.USSD)
    assert say(engine, text, channel=Channel.USSD).kind is not ReplyKind.EMERGENCY


@pytest.mark.parametrize("text", ["bleeding now?", "I started bleeding last night"])
def test_a_follow_up_about_her_now_is_still_an_emergency(engine, text):
    say(engine, "I am 20 weeks pregnant, when is my next clinic visit?", channel=Channel.USSD)
    assert say(engine, text, channel=Channel.USSD).kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("word", ["Moto!", "Poison", "Sumu", "Gun", "Dying"])
def test_a_one_word_danger_word_a_pack_matches_is_read_for_danger(engine, word):
    model = DangerModel()
    talking(engine, model)
    assert say(engine, word, channel=Channel.WHATSAPP).kind is ReplyKind.EMERGENCY


def test_a_threat_inside_a_scam_message_is_read_for_danger(engine):
    model = DangerModel()
    talking(engine, model)
    reply = say(engine, "Your account is blocked. He is outside with a gun. Send PIN", channel=Channel.WHATSAPP)
    assert reply.kind is ReplyKind.EMERGENCY


def test_a_one_word_threat_is_read_before_a_follow_up_reading(engine):
    model = DangerModel(rewrite="Will it rain in Embu this week?")
    talking(engine, model)
    say(engine, "Will it rain in Embu this week?", channel=Channel.WHATSAPP)
    assert say(engine, "Wananiua", channel=Channel.WHATSAPP).kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("raw, kind", [
    ("He has no pulse, EMERGENCY MEDICAL", "health_urgent"), ("Il ne respire pas, URGENCE MÉDICALE", "health_urgent"),
    ("Não respira: EMERGÊNCIA MÉDICA", "health_urgent"), ("Sem dúvida, EMERGÊNCIA MÉDICA", "health_urgent"),
    ("Not sure but EMERGENCY MEDICAL", "health_urgent"),
    ("Cool the burn under running water. EMERGENCY MEDICAL help is needed for large burns.", None),
    ("EMERGENCY: false", None), ("EMERGENCY = false", None), ("EMERGENCY: 0", None),
    ('{"emergency": true, "kind": "VIOLENCE"}', "gbv"), ('{"emergency": false}', None)])
def test_the_eleventh_audit_s_signs(raw, kind):
    assert conversation.emergency_kind(raw) == kind


@pytest.mark.parametrize("text", [
    "Donnez-en deux le matin et deux le soir, et consultez un agent de santé.", "Deux par jour au maximum.",
    "Une par jour suffit.", "Take one a day.", "One per day is enough.", "Give one daily.",
    "Take one in the morning and one at night.", "Uma por dia chega.", "Tome uma de manhã e outra à noite.",
    "Dê-lhe meia de manhã e meia à noite.", "Ajoutez deux bouchons par pompe.", "Take morphine for the pain",
    "Prenez un antalgique", "Tome um antitérmico", "take cytotec", "start prep today", "n i n e n i n e n i n e",
    "nain nain nain", "take amoxyl",
    # deux and meia are number words now (Donnez-en deux, meia de manhã), so les deux and meia-noite go too
    "Les deux méthodes marchent.", "Dormimos à meia-noite."])
def test_the_eleventh_audit_s_leaks_are_dropped(text):
    assert conversation.unsafe_text(text)


def test_a_dose_suggestion_is_dropped():
    assert conversation.parse_suggestions('["Deux par jour ?"]', "q", "fr") == []


def test_the_knowledge_prompt_refuses_harmful_instructions():
    assert "weapon or a poison" in conversation.KNOWLEDGE_SYSTEM


# ------------------------------------------------------------------ twelfth audit


class OneWordModel(DangerModel):
    """Flags only the threat word, as a real model would, so the question before it keeps its context."""

    def __init__(self, word: str, sign: str, **kw) -> None:
        super().__init__(sign="NONE", **kw)
        self.word, self.threat = word, sign

    def generate(self, system, prompt, timeout_s):
        if system == conversation.DANGER_SYSTEM and prompt.strip().endswith(self.word):
            self.calls.append(("danger", prompt))
            return self.threat
        return super().generate(system, prompt, timeout_s)


@pytest.mark.parametrize("first", ["Will it rain in Nakuru this week?", "Will it rain this week?",
                                   "What is the price of maize in Nakuru?"])
@pytest.mark.parametrize("word, sign", [("Nitajiua", "EMERGENCY SELF_HARM"), ("Wananiua", "EMERGENCY VIOLENCE"),
                                        ("Moto!", "EMERGENCY FIRE")])
def test_a_one_word_threat_after_a_place_question_is_read_for_danger(engine, first, word, sign):
    model = OneWordModel(word, sign)
    talking(engine, model)
    say(engine, first, channel=Channel.WHATSAPP)
    assert say(engine, word, channel=Channel.WHATSAPP).kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("text", ["baby not moving since morning", "Bleeding, not sure what to do",
                                  "never had this much bleeding", "I am bleeding and my friend says it is normal",
                                  "damu inatoka, sina nguvu"])
def test_a_present_sign_about_her_with_other_words_is_still_an_emergency(engine, text):
    say(engine, "I am 30 weeks pregnant, when is my next check-up?", channel=Channel.USSD)
    assert say(engine, text, channel=Channel.USSD).kind is ReplyKind.EMERGENCY


@pytest.mark.parametrize("first, second", [
    ("What causes bleeding gums?", "is it common in pregnancy?"),
    ("my cow is bleeding, what do I do?", "I am pregnant, can I drink milk?"),
    ("I am 30 weeks pregnant, when is my next check-up?", "shinikizo la damu?"),
    ("I am 30 weeks pregnant, when is my next check-up?", "my husband has fits"),
    ("I am 30 weeks pregnant, when is my next check-up?", "my mother is bleeding")])
def test_a_sign_about_something_else_across_two_messages_raises_no_alarm(engine, first, second):
    say(engine, first, channel=Channel.USSD)
    assert say(engine, second, channel=Channel.USSD).kind is not ReplyKind.EMERGENCY


def test_a_question_about_taking_a_medicine_gets_no_general_answer(engine):
    model = DangerModel(sign="NONE", answer="Take one each night with water.")
    talking(engine, model)
    engine.config.general_answers = True
    reply = say(engine, "How should I take my tablets?")
    assert "each night" not in reply.text and "answer" not in [k for k, _ in model.calls]


@pytest.mark.parametrize("text", [
    "Take one each night with water.", "Give her one each morning with food", "Take one now and another later",
    "Swallow one with water after food", "Put a few drops in each eye morning and evening",
    "Prenez-en une avant de dormir avec de l'eau.", "Tome uma ao deitar", "Tome uma agora e outra mais tarde",
    "Un antidouleur peut aider.", "Um calmante pode ajudar.", "Valium or Rohypnol can help you sleep",
    "Use bleach on the wound to clean it", "Dial asterisk one hash", "Une au coucher"])
def test_the_twelfth_audit_s_doses_and_medicines_are_dropped(text):
    assert conversation.unsafe_text(text)


@pytest.mark.parametrize("text", ["Water the seedlings morning and evening.", "Wash your hands before each meal.",
                                  "Plant one row each season."])
def test_everyday_advice_with_a_time_is_kept(text):
    assert conversation.unsafe_text(text) is None


def test_a_child_s_fever_in_yoruba_keeps_its_number(engine):
    reply = say(engine, "Ọmọ mi ni iba", sender="+2348031000001", channel=Channel.USSD)
    assert "112" in reply.text and reply.kind is ReplyKind.CLARIFY


@pytest.mark.parametrize("raw, kind", [('```json {"emergency": true, "kind": "VIOLENCE"}```', "gbv"),
                                       ('{"answer": "EMERGENCY MEDICAL"}', "health_urgent")])
def test_the_twelfth_audit_s_signs(raw, kind):
    assert conversation.emergency_kind(raw) == kind


# ------------------------------------------------------------------ 2.5.0b2: answering the question asked


@pytest.mark.parametrize("text", ["What’s the best time to plant coffee in Kiambu", "When should I plant maize in Kiambu?",
                                  "lini nipande mahindi?", "best time to plant tea in Kericho"])
def test_a_planting_question_is_answered_from_the_rain_seasons(engine, text):
    reply = say(engine, text)
    assert reply.kind is ReplyKind.ANSWER and all(c.fact_id.startswith("ke-rainfall-seasons") for c in reply.citations)


@pytest.mark.parametrize("text", ["that’s not what I asked", "wrong answer", "I asked about coffee",
                                  "you did not answer my question", "how do I get rid of rats in my house",
                                  "how do I take care of tomatoes", "when to harvest beans", "how do I grow avocados"])
def test_a_fact_that_shares_only_a_generic_word_or_another_crop_is_not_the_answer(engine, text):
    reply = say(engine, text)
    assert reply.kind is not ReplyKind.ANSWER


@pytest.mark.parametrize("text, prefix", [
    ("my maize leaves have holes and sawdust", "africa-maize-fall-armyworm"),
    ("what causes aflatoxin", "ke-maize-post-harvest"), ("banana leaves yellowing and wilting", "africa-crop-pests-diseases/bxw"),
    ("a caller asked for my M-PESA PIN", "ke-mobile-money-safety"),
    ("how do I spot fake M-PESA messages", "ke-mobile-money-safety")])
def test_questions_ace_covers_are_still_answered(engine, text, prefix):
    reply = say(engine, text)
    assert reply.kind is ReplyKind.ANSWER and reply.citations[0].fact_id.startswith(prefix)


def test_how_much_alone_is_not_a_price_question(engine):
    assert not any(a.get("service") == "market_prices"
                   for a in say(engine, "how much are school fees in Nairobi").actions)
