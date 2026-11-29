"""The engine: one pipeline behind every entry point.

    identity -> country -> safety rail -> commands -> Scam Shield -> V2 services -> retrieval -> compose -> reply

Every stage is small, replaceable and tested on its own. The order is the
design: nothing can delay or override an emergency, and nothing reaches a
person unless it is grounded in a checked fact or is a fixed system message.

One engine serves every covered country at once. The caller's dialling code
picks the country, so packs, emergency numbers and the default language are
always the ones for that caller.
"""
from __future__ import annotations

import inspect
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from . import conversation, encoding, i18n
from .commands import LANGUAGE_COMMANDS, Command, language_menu, parse_command, say
from .context.packs import ContextPack, load_packs
from .context.schema import Contact, ContextFact, ReviewStatus
from .context.store import _GENERIC as _GENERIC_TERMS
from .context.store import ContextQuery, ContextStore, ScoredFact
from .countries import COUNTRIES, country_for_msisdn, default_language, readable
from .identity import WEB_PREFIX, Profile, ProfileStore, normalize_msisdn, web_country
from .langid import LanguageIdentifier, carries_language, confirmed_by, content, detect_language, unread_language
from .models import Channel, Citation, Message, Reply, ReplyKind
from .router import Budget, ExtractiveComposer, GroundedGenerator
from .safety import (
    CHILD,
    CHILD_HARM,
    OR_WORD,
    POSTPARTUM,
    PREGNANCY,
    EscalationPolicy,
    HandoffSink,
    InMemoryHandoffs,
    alarm_language,
    call_line,
    contacts_for,
    emergency_text,
    format_numbers,
)
from .scam import GENERIC_REPORT_LINE, HEADLINES, NEUTRAL_ADVICE, REPORT_LINE, SIGNS_LABEL, ScamReport, Verdict, analyse
from .services import (
    PLACE_SERVICES,
    SERVICES,
    ServiceHub,
    add_known_words,
    answered_name,
    bare_name,
    detect,
    needs_named_place,
    unknown_place,
)
from .snapshots import SnapshotStore, default_root
from .text import (
    SUPPORTED_LANGUAGES,
    has_marker,
    phrase_in,
    script_language,
    terms,
    token_hay,
    tokens,
    truncate_words,
    wants_action,
)
from .tips import Tip, TipQueue

CHANNEL_BUDGETS: dict[Channel, Budget] = {
    Channel.USSD: Budget(max_chars=150, short=True, max_facts=1),
    Channel.SMS: Budget(max_chars=450, short=True, max_facts=3),     # three GSM-7 segments
    Channel.RCS: Budget(max_chars=450, short=True, max_facts=3),     # fits SMS, so a fallback never cuts it
    Channel.VOICE: Budget(max_chars=320, short=True, max_facts=2),
    Channel.RADIO: Budget(max_chars=320, short=True, max_facts=2),
    Channel.WHATSAPP: Budget(max_chars=1200, short=False, max_facts=3),
    Channel.APP: Budget(max_chars=1500, short=False, max_facts=4),
    Channel.API: Budget(max_chars=1500, short=False, max_facts=4),
    Channel.AGENT: Budget(max_chars=1500, short=False, max_facts=4),
}


SAFETY_CONTEXT = {"pregnancy_companion": "pregnant"}
_BABY = frozenset({"baby", "my baby", "mtoto mchanga", "bebe"})  # in pregnancy, the baby in the womb
_WOMB = ("womb", "in my belly", "tumboni", "kicking", "kicks", "dans le ventre", "na barriga")


_SIGN_WORDS = (r"bleed\w*|blood|haemorrhag\w*|hemorrhag\w*|fits?|seizures?|convulsions?|damu|degedege|saign\w*|sang|"
               r"hémorrag\w*|sangr\w*|sangue|hemorrag\w*|convuls\w*")
# a negation that governs a sign: no bleeding, not bleeding, hakuna damu, pas de saignement, sem sangramento
_DENIED = re.compile(r"(?<![\w])(?:no|not|without|hakuna|sina|hana|pas\s+de|pas\s+d'|aucun\w*|sans|sem|nenhum\w*|"
                     r"não|nao)\s+(?:\w+\s+)?(?:" + _SIGN_WORDS + r")(?![\w])", re.I)
# a sign that is about a body part, an animal or another person: bleeding gums, nose bleeding, my cow is bleeding
_ELSEWHERE = (r"gums?|nose|mouth|tooth|teeth|finger|hand|leg|arm|knee|ear|eye|wound|fizi|pua|mdomo|jino|meno|kidole|"
              r"gencives?|nez|bouche|dents?|doigt|gengivas?|nariz|boca|dentes?|dedo")
_ABOUT_ELSEWHERE = re.compile(
    r"(?<![\w])(?:" + _ELSEWHERE + r")(?:\W+\w+){0,3}?\W+(?:" + _SIGN_WORDS + r")(?![\w])"
    r"|(?<![\w])(?:" + _SIGN_WORDS + r")(?:\W+\w+){0,3}?\W+(?:" + _ELSEWHERE + r")(?![\w])"
    r"|(?<![\w])(?:my|his|her|our|the|a|mon|ma|mes|sa|son|minha|meu|a minha|o meu|wangu|yangu|wetu)\s+(?:cow|goat|dog|"
    r"cat|chicken|sheep|animal|sister|brother|father|mother|husband|friend|neighbou?r|son|daughter|vache|chèvre|"
    r"chien|sœur|frère|père|mère|mari|ami|amie|voisin\w*|vaca|cabra|cão|irmã|irmão|pai|mãe|marido|amig[oa]|"
    r"vizinh[oa]|ng'?ombe|mbuzi|mbwa|paka|kuku|dada|kaka|mume|rafiki|jirani)\W+(?:\w+\W+){0,3}?(?:"
    + _SIGN_WORDS + r"|is bleeding|has fits)(?![\w])", re.I)
# a sign named as a test or a measure, or long in the past: blood pressure, prise de sang, I had bleeding last year
_NOT_A_SIGN_NOW = ("blood pressure", "blood test", "blood sugar", "blood group", "shinikizo la damu", "kipimo cha damu",
                   "pime damu", "kupima damu", "vipimo vya damu", "tension", "prise de sang", "analyse de sang",
                   "analyses de sang", "groupe sanguin", "exame de sangue", "análise ao sangue", "análises ao sangue",
                   "análise de sangue", "tensão arterial", "pressão arterial", "last year", "last month", "years ago",
                   "months ago", "as a child", "when she was", "when i was", "mwaka jana", "zamani", "l'année dernière",
                   "l'an dernier", "il y a des années", "ano passado", "há anos", "em criança", "quando era")


def _not_her_sign_now(text: str) -> bool:
    """True when a message denies a sign, names it as a test or a measure, puts it long in the past or says it is
    about a body part, an animal or another person, so it is not read with a pregnancy question beside it: no
    bleeding, blood pressure?, I had bleeding last year, bleeding gums, my cow is bleeding. A sign about her, now,
    still is: bleeding now?, the baby is not moving, never had this much bleeding, damu inatoka, sina nguvu."""
    low = " ".join(text.casefold().split())
    return bool(_DENIED.search(low) or _ABOUT_ELSEWHERE.search(low)) or any(p in low for p in _NOT_A_SIGN_NOW)


# A planting question: plant as a verb (never plants, plantation or a power plant) with a word that asks when
_PLANT_WORDS = re.compile(
    r"(?<![\w])(?:(?<!power )(?<!nuclear )(?<!treatment )(?<!water )(?<!processing )plant(?![\w])"
    r"(?! (?:manager|managers|pot|pots|food|based|hire)(?![\w]))|planting|sow|sowing|"
    r"kupanda|panda|nipande|tupande|apande|wapande|planter|semer|semis|plantar|semear|plantio|sementeira)(?![\w])", re.I)
_WHEN_WORDS = re.compile(
    r"(?<![\w])(?:when|time(?! of day)|(?:best|right|good|ideal|what|which) (?:month|season)|season|seasons|"
    r"lini|wakati gani|wakati wa|msimu|mwezi gani|quand|quel mois|quelle période|quelle periode|quelle saison|saison|"
    r"quando|que mês|qual mês|que mes|qual mes|época|epoca|altura)(?![\w])", re.I)
# Words a planting question may carry beside the crop, the place and its plant and when words: rains, should, I
_PLANTING_EXTRA = ("rain", "rains", "mvua", "pluie", "pluies", "chuva", "chuvas", "long rains", "short rains", "masika",
                   "vuli", "this", "year", "sasa", "now", "seedling", "seedlings", "miche", "mche", "farmer", "farmers",
                   "wakulima", "mkulima", "mzuri", "bora", "plants", "together", "my", "do", "does", "county", "counties",
                   "kaunti", "seed", "seeds", "mbegu", "dry", "arid", "semi", "areas",
                   "variety", "varieties", "aina", "maturing", "early", "certified", "drought", "tolerant",
                   "soil", "soils", "deep", "spell", "region", "district", "province", "central", "western", "eastern",
                   "northern", "southern", "coast", "rift", "valley", "area", "eneo", "mkoa", "wilaya", "région",
                   "região")


# Crops people farm, in English, Swahili, French and Portuguese, each under the name ACE's facts use as a subject
_CROP_NAMES = {
    "maize": ("maize", "corn", "mahindi", "maïs", "milho"),
    "beans": ("bean", "beans", "maharagwe", "haricot", "haricots", "feijao", "feijão"),
    "cassava": ("cassava", "muhogo", "mihogo", "manioc", "mandioca"),
    "banana": ("banana", "bananas", "ndizi", "migomba", "mgomba", "bananier", "banane", "bananes", "bananeira",
               "plantain", "matoke", "matooke"),
    "tomato": ("tomato", "tomatoes", "nyanya", "tomate", "tomates", "tomateiro", "tomateiros"),
    "coffee": ("coffee", "kahawa", "café", "cafe"), "tea": ("tea", "chai", "thé"),
    "potato": ("potato", "potatoes", "viazi", "pomme de terre", "batata"), "rice": ("rice", "mchele", "mpunga", "riz", "arroz"),
    "sorghum": ("sorghum", "mtama", "sorgho", "mapira"), "millet": ("millet", "ulezi", "mexoeira"),
    "wheat": ("wheat", "ngano", "blé", "trigo"), "groundnut": ("groundnut", "groundnuts", "peanut", "peanuts", "karanga",
                                                         "arachide", "arachides", "amendoim"),
    "avocado": ("avocado", "avocados", "parachichi", "avocatier", "abacate"), "mango": ("mango", "mangoes", "embe", "manga",
                                                                                  "mangue"),
    "onion": ("onion", "onions", "kitunguu", "vitunguu", "oignon", "cebola"), "cabbage": ("cabbage", "kabichi", "chou",
                                                                                         "couve", "kale", "sukuma",
                                                                                         "sukuma wiki"),
    "cotton": ("cotton", "pamba", "coton", "algodão"), "sugarcane": ("sugarcane", "miwa", "canne", "cana"),
    "yam": ("yam", "yams", "igname", "inhame"), "cocoa": ("cocoa", "cacao", "cacau"), "cashew": ("cashew", "korosho",
                                                                                              "cajou", "caju"),
    "sweet potato": ("sweet potato", "viazi vitamu", "patate douce", "batata doce"),
    "green gram": ("green gram", "green grams", "ndengu", "pojo", "mung bean", "mung beans"),
    "cowpea": ("cowpea", "cowpeas", "kunde", "niébé", "niebe", "feijão nhemba"),
}
_CROP_RE = {crop: re.compile(r"(?<![\w])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w])", re.I)
            for crop, names in _CROP_NAMES.items()}


def _crops_named(text: str) -> set[str]:
    """The crops a question names, under the names ACE's facts use: when to harvest beans names beans."""
    named = {crop for crop, rx in _CROP_RE.items() if rx.search(text)}
    if "sweet potato" in named:
        named.discard("potato")
    return named


def _asks_when_to_plant(text: str, places: frozenset[str] = frozenset(), known=lambda term: False) -> bool:
    """When should I plant maize?, best time to plant coffee, lini nipande mahindi?, quand semer le maïs ?, or plant
    alone. Never a question that also names something ACE has facts about: best time to spray tomato plants for
    tuta, when should I plant maize to avoid armyworm. A word ACE knows nothing of (Mwea) does not stop it."""
    content = _content_terms(text)
    asks = bool(_PLANT_WORDS.search(text) and _WHEN_WORDS.search(text)) or bool(content) and content <= _PLANTING_ALONE
    extra = content - _GENERIC_TERMS - places - _CROP_TERMS - _PLANTING_TERMS
    return asks and not any(known(t) for t in extra) and not _NOT_TIMING.search(text)


# Planting questions about how, not when: fertilizer at planting, spacing, seed rate, depth
_NOT_TIMING = re.compile(r"(?<![\w])(?:fertili[sz]er\w*|manure|mbolea|samadi|engrais|adubo|spacing|nafasi|seed rate|"
                         r"depth|how deep|kina|how many seeds|how far apart)(?![\w])", re.I)


def _content_terms(text: str) -> set[str]:
    return {t for t in terms(text) if len(t) >= 3 and not t.isdigit()}


def _words_terms(words) -> frozenset[str]:
    return frozenset(t for w in words for t in terms(w, drop_stopwords=False))


_CROP_TERMS = _words_terms(n for names in _CROP_NAMES.values() for n in names)
_PLANTING_ALONE = _words_terms(("plant", "planting", "sow", "sowing", "season", "seasons", "msimu", "kupanda",
                                "saison", "semis", "plantio", "época"))
_PLANTING_TERMS = _PLANTING_ALONE | _words_terms((*_PLANTING_EXTRA, "when", "time", "month", "best", "right", "good",
                                                  "ideal", "what", "which", "lini", "wakati", "gani", "mwezi", "quand",
                                                  "mois", "quel", "quelle", "période", "periode", "quando", "mês", "mes",
                                                  "qual", "epoca", "altura", "panda", "nipande", "tupande", "apande",
                                                  "wapande", "planter", "semer", "plantar", "semear", "sementeira",
                                                  "should", "can", "start"))

# Words for what holds across crops: a pest of many crops, storage, drying, aflatoxin
_PESTS_ACROSS = _words_terms((
    "armyworm", "armyworms", "viwavijeshi", "kiwavijeshi", "chenille", "chenilles", "légionnaire", "lagarta", "locust",
    "locusts", "nzige", "criquet", "gafanhoto", "stemborer", "stalk borer", "striga", "aflatoxin", "aflatoxins",
    "aflatoxine", "aflatoxina", "push", "pull", "desmodium", "napier", "brachiaria", "sawdust", "frass"))
# Storing and drying grain holds for grains and pulses, never for fresh produce: how do I store onions is not
# answered by drying maize to 13 per cent, nor avocados by airtight bags
_GRAIN_CARE = _words_terms((
    "weevil", "weevils", "dumuzi", "charançon", "gorgulho", "mould", "mold", "moldy", "store", "storage", "stored",
    "storing", "kuhifadhi", "hifadhi", "ghala", "stockage", "stocker", "armazenar", "armazenamento", "dry", "drying",
    "dried", "kukausha", "kausha", "sécher", "séchage", "secar", "secagem", "moisture", "unyevu", "humidité",
    "humidade", "pics", "hermetic", "hermétique", "thresh", "threshing", "kupura", "shelling"))
_GRAINS = frozenset({"maize", "beans", "sorghum", "millet", "rice", "wheat", "groundnut", "green gram", "cowpea"})
_MANY_CROPS = _PESTS_ACROSS | _GRAIN_CARE


def _holds_across(shared: set[str], crops: set[str]) -> bool:
    """True when what a fact shares with a question holds for the crops it names: a pest of many crops, or storing
    and drying for grains and pulses."""
    return bool(shared & _PESTS_ACROSS) or bool(shared & _GRAIN_CARE) and crops <= _GRAINS


# A request for an ambulance, the police or the fire brigade, or a bare call for help: the country's emergency
# numbers answer it on every channel, with or without a model, whatever pack shares a word with it
_EMERGENCY_SERVICE = re.compile(
    r"(?<![\w])(?:ambulances?|ambulensi|ambulância|ambulancia|police|polisi|polícia|policia|fire brigade|firefighters?|"
    r"fire service|zimamoto|pompiers|bombeiros|emergency|emergencies|dharura|urgence|urgences|emergência|emergencia|"
    r"emergências)(?![\w])", re.I)
_SERVICE_TERMS = _words_terms(("ambulance", "ambulances", "ambulensi", "ambulância", "ambulancia", "police", "polisi",
                               "polícia", "policia", "fire", "brigade", "firefighters", "zimamoto", "pompiers",
                               "bombeiros", "red cross", "msalaba mwekundu"))
_CALL_FOR = re.compile(
    r"(?<![\w])(?:need|needs|needed|want|call|send|come|now|help|number|numbers|urgent|urgently|quick|quickly|"
    r"station|bring|get|fetch|please|pls|abeg|nahitaji|nataka|tunataka|leta|niletee|tuletee|veux|venir|quero|chamem|"
    r"tragam|traga|"
    r"tunahitaji|piga|tuma|njoo|sasa|haraka|namba|nambari|msaada|kituo|besoin|appeler|appelez|envoyer|envoyez|"
    r"maintenant|numéro|numero|vite|preciso|precisamos|chamar|chame|ligar|mandar|agora|número|rápido|rapido|"
    r"esquadra|commissariat)(?![\w])", re.I)
# A service named for something other than calling it: joining the police, a police clearance certificate,
# emergency contraception, an emergency loan, the emergency exit, bail money a scammer asks for
_NOT_A_CALL = re.compile(
    r"(?<![\w])(?:clearance|certificate|join|joining|recruit\w*|career|become|becoming|contracepti\w*|loans?|"
    r"m-shwari|mshwari|exit|exits|bail|fine|fines|bribe|salary|salaries|abstract|opening|hours|buy|land|kujiunga|"
    r"rejoindre|"
    r"devenir|recrutement|ingressar|tornar|empréstimo|prêt|mkopo)(?![\w])", re.I)
_AMBULANCE = re.compile(r"(?<![\w])(?:ambulances?|ambulensi|ambulância|ambulancia)(?![\w])", re.I)
_HELP_ALONE = re.compile(
    r"(?:please |pls |)(?:i need help|we need help|need help|help me|help us|help|nahitaji msaada|tunahitaji msaada|"
    r"msaada|nisaidie|tusaidie|saidia|niokoe|au secours|à l'aide|a l'aide|aidez-moi|aidez moi|socorro|"
    r"preciso de ajuda|precisamos de ajuda|me ajude|ajuda)(?: here| please| now| sasa| hapa| haraka| vite| agora| aqui)*",
    re.I)
_SERVICE_ALONE = re.compile(r"(?:the |an |)(?:ambulance|police|emergency|polisi|ambulensi|dharura|pompiers|bombeiros|"
                            r"urgence|emergência|emergencia)(?: please| now| sasa| haraka)?", re.I)
_FIRE_ALONE = re.compile(r"(?:there is a |)fire(?: now)?|fire fire|moto|moto moto|kuna moto|nyumba inaungua|au feu|"
                         r"incendie|fogo|incêndio|incendio", re.I)


# Violence happening or threatened: a weapon, a beating, a threat to kill, a break in. The safety rail of 2.4.2 does
# not catch these, and 2.4.2 and 2.5.0b1 gave the numbers only because an off topic pregnancy fact carried them
# A weapon or a beating near the person: never cancelled by who is named (my mum, my parents) or what is at stake
# (my maize), only by a tool, a sport or a kitchen (sharpen my machete, beating the eggs, beats my son at chess)
_WEAPON = re.compile(
    r"(?<![\w])(?:guns?|pistol|rifle|knife|knives|machetes?|pangas?|stab|stabbed|stabbing|strangl\w*|kidnap\w*|"
    r"rape\w*|beating|beats|beaten|bunduki|kisu|visu|fusil|couteau|couteaux|machette|faca|facas|catana|arma|armas|"
    r"bater|batendo|frappe|frapper|anampiga|ananipiga|wanatupiga|anapiga|wanampiga)(?![\w])", re.I)
_TOOL_USE = re.compile(
    r"(?<![\w])(?:eggs?|cake|chess|draughts|game|games|match|team|fork|sharpen\w*|clear|clearing|bush|grass|dog|"
    r"chef|potatoes|buy|shop|price|cost|striga|record|drum|drums|heart|film|movie|song|songs|story|novel|book|news|"
    r"photos?|video|toy|cartoon|kitchen|rope|tied|shed)(?![\w])", re.I)
# Words that are threats in a sentence and idioms in another: kill, shoot, attack. These alone are cancelled by
# an idiom's words (these school fees will kill me, my mum will kill me if I am late, aphids attack my beans)
_THREAT = re.compile(
    r"(?<![\w])(?:shoot|shooting|kill|kill me|kill us|kill my|threaten\w*|(?:attack\w*|attacked) (?:me|us|my|him|her)|"
    r"(?:was|were|being|got|been) attacked|attacked on|choking|ataniua|wataniua|atamuua|wanavunja|ubakaji|tuer|"
    r"matar|will not live|won't live|not live to see|burn me|burn us)(?![\w])", re.I)
_IDIOM = re.compile(
    r"(?<![\w])(?:song|songs|music|film|movie|photos?|pictures?|headache|my back|exam|fireworks|story|novel|book|news|"
    r"drama|series|video game|killing me|weevils?|pests?|insects?|armyworms?|weeds?|rats?|mice|snakes?|bees|"
    r"mosquito\w*|fees|debt|boss|teacher|mum|mom|dad|parents|grades|homework|laughter|kindness|heat|drought|haha|"
    r"lol|coach|training|interview|video|wedding|portrait|photographer|debate|meeting|game|aphids?|termites?|"
    r"monkeys?|birds?|virus|hike|factures|travail|examen|rire|blagues|cockroach\w*|"
    r"ticks?)(?![\w])", re.I)
# Danger in itself, whoever it is about: someone is breaking in, armed men at the door, they will burn our house
_DANGER_NOW = re.compile(
    r"(?<![\w])(?:breaking in|breaking into|break in|broke in|break my door|pulled a gun|shooting at|men with guns|"
    r"armed men|homens armados|hommes armés|majambazi wameingia|wanavunja|burn (?:our|my|the) (?:house|home))(?![\w])",
    re.I)
# Thieves or robbers count only while they are there: thieves are breaking into my house, armed robbers are in my
# house, wezi wanavunja nyumba; never thieves stole my maize last week
_INTRUDERS = re.compile(r"(?<![\w])(?:thie(?:f|ves)|robbers?|wezi|majambazi|voleurs|braqueurs|ladrões|ladroes|"
                        r"assaltantes|armed|armados|armés|someone|somebody|intruders?)(?![\w])", re.I)
_THERE_NOW = re.compile(r"(?<![\w])(?:house|home|door|gate|compound|outside|here|now|right now|nyumba|nyumbani|"
                        r"mlangoni|sasa|maison|porte|dehors|maintenant|casa|porta|agora|fora)(?![\w])", re.I)
_PAST = re.compile(r"(?<![\w])(?:stole|stolen|took|taken|last (?:night|week|month|year)|yesterday|walioiba|"
                   r"waliiba|ont volé|roubaram)(?![\w])", re.I)
_NOW_OR_NEAR = re.compile(
    r"(?<![\w])(?:now|right now|outside|gate|compound|door|house|home|here|me|us|my|our|i|i am|i'm|we are|followed|"
    r"following|neighbou?r|sasa|nje|mlangoni|nyumba|nyumbani|wangu|yangu|maintenant|dehors|porte|maison|ma|mon|mes|"
    r"agora|fora|porta|casa|minha|meu)(?![\w])", re.I)


_PERSON_HEALTH = re.compile(
    r"(?<![\w])(?:pregnant|pregnancy|baby|babies|newborn|child|children|son|daughter|mjamzito|ujauzito|mimba|mtoto|"
    r"watoto|enceinte|grossesse|bébé|bebe|enfant|enfants|grávida|gravida|gravidez|bebé|bebê|criança|crianca)(?![\w])",
    re.I)


def _tells_of_violence(text: str) -> bool:
    """A man with a gun is in our compound, he is beating my sister right now, he says he will kill me, wezi
    wanavunja nyumba. Not a song, a headache or killing weevils."""
    low = " ".join(text.casefold().split())
    if _DANGER_NOW.search(low) or _INTRUDERS.search(low) and _THERE_NOW.search(low) and not _PAST.search(low):
        return True
    near = bool(_NOW_OR_NEAR.search(low))
    if _WEAPON.search(low) and near and not _TOOL_USE.search(low):
        return True
    return bool(_THREAT.search(low) and near and not _IDIOM.search(low))


# A child married or put to work: the child helpline answers, in the country's own words or not
_CHILD_HARM = re.compile(
    r"(?<![\w])(?:child marriage|early marriage|forced marriage|marrying me|marry me off|forced to marry|"
    r"child labou?r|kuozwa|anaozwa|ninaozwa|ataozwa|wanamwoza|ndoa ya mapema|ndoa za mapema|ndoa ya utotoni|"
    r"ndoa za utotoni|ajira ya watoto|ajira kwa watoto|mariage forcé|mariage précoce|mariage d'enfant|"
    r"travail des enfants|casamento forçado|casamento precoce|casamento infantil|trabalho infantil)(?![\w])", re.I)


_URGENT_BODY = re.compile(
    r"(?<![\w])(?:bleeding|bleeds|unconscious|not breathing|stopped breathing|fell from|fallen from|snake bit\w*|"
    r"snakebite|swallowed|overdose|poison\w*|burned|burnt|seizure|convuls\w*|fainted|collapsed|damu inatoka|"
    r"anavuja damu|amezimia|hapumui|ameanguka|saigne|inconscient|ne respire pas|sangra|sangrando|inconsciente|"
    r"não respira)(?![\w])", re.I)
_CHILD_TERMS = _words_terms(("son", "sons", "daughter", "daughters", "child", "children", "baby", "kid", "kids",
                             "mtoto", "watoto", "enfant", "criança", "filho", "filha"))
_STUDY = re.compile(r"(?<![\w])(?:essay|law|laws|legal|sheria|insha|loi|lei|homework|assignment|project|statistics|"
                    r"research)(?![\w])", re.I)


def _asks_for_emergency(text: str) -> bool:
    """I need an ambulance, call the police, nahitaji polisi, j'ai besoin d'une ambulance, preciso da polícia, help.
    Not a question that only mentions the police: how much is a police clearance certificate."""
    low = " ".join(re.sub(r"[^\w' -]", " ", text.casefold()).split())
    if _HELP_ALONE.fullmatch(low) or _FIRE_ALONE.fullmatch(low) or _SERVICE_ALONE.fullmatch(low):
        return True
    if _AMBULANCE.search(low):  # an ambulance is only ever wanted to be called
        return True
    return bool(_EMERGENCY_SERVICE.search(low) and _CALL_FOR.search(low)) and not _NOT_A_CALL.search(low)


def _about_a_child(text: str) -> bool:
    """True when a message is about a child and not about a pregnancy or a birth."""
    hay = token_hay(text)
    child = any(phrase_in(hay, p) for p in CHILD if p not in _BABY)
    pregnancy = any(phrase_in(hay, p) for p in (*PREGNANCY, *POSTPARTUM, *_WOMB))
    return child and not pregnancy


_HELP = ("call", "number", "helpline", "help line", "hotline", "who do i call", "namba", "nambari", "piga simu",
         "msaada", "numero", "appeler", "aide", "ajuda", "ligar", "linha", "protect", "protection", "labour", "labor",
         "child marriage", "early marriage", "report", "ulinzi", "ndoa", "ajira ya watoto", "travail des enfants",
         "mariage", "signaler", "trabalho infantil", "casamento", "denunciar")


def _asks_for_help(text: str) -> bool:
    """True when a message asks for a number or help, or tells of harm to a child, so a helpline answers it."""
    hay = token_hay(text)
    return any(phrase_in(hay, p) for p in (*_HELP, *CHILD_HARM))


SERVICE_TITLES = {sid: dict(getattr(svc, "title", {}) or {}) for sid, svc in SERVICES.items()}
# Channels that never call a language model: USSD sessions time out in seconds and a call cannot pause for one.
EXTRACTIVE_ONLY = frozenset({Channel.USSD, Channel.VOICE})
# Channels that show tappable suggestions, so a model reads the person's intent to write them only here.
SUGGESTING = frozenset({Channel.WHATSAPP, Channel.RCS})
# Channels where a person, not a program, reads the reply. Only here does a model read a follow-up or add general
# knowledge: the API and MCP keep ACE's contract of checked answers or a plain no, since an assistant calling ACE
# brings its own model.
CONVERSING = frozenset({Channel.SMS, Channel.WHATSAPP, Channel.RCS, Channel.APP})


@dataclass
class EngineConfig:
    country: str | None = None      # None: detect from each caller's number; set it to pin one country
    default_language: str = "en"    # used when the country is unknown
    min_review: ReviewStatus = ReviewStatus.SOURCED
    # TIP stores what a person types for expert review. A deployment with no reviewer, such as a public demo, switches
    # it off: TIP is then read as an ordinary message, and help and clarify replies do not offer it.
    tips: bool = True
    include_verified: bool = False  # True only when this deployment holds a verified tier license
    budgets: dict[Channel, Budget] = field(default_factory=lambda: dict(CHANNEL_BUDGETS))
    # Optional: a fuller language identifier that confirms a message is in a language ACE does not speak before ACE
    # says so (see ace_engine.langid). Without one, ACE's own character profiles decide.
    language_identifier: LanguageIdentifier | None = None
    # With a model on: when ACE has no source, add the model's general knowledge, labelled as not checked by ACE.
    # Off unless a deployment asks for it (build_engine turns it on unless ACE_GENERAL_ANSWERS=off), so a library
    # user who adds a model for rephrasing never gets general answers without choosing them.
    general_answers: bool = False
    # ...but never on a real WhatsApp line unless chosen, since WhatsApp's business terms bar general purpose AI
    # assistants (docs/channels.md). Follow-ups and suggestions still run there. The web phone's WhatsApp view is a
    # demonstration, not a WhatsApp line, so it shows general answers like the other channels.
    general_answers_whatsapp: bool = False


class Engine:
    def __init__(self, store: ContextStore, packs: list[ContextPack] | None = None,
                 profiles: ProfileStore | None = None,
                 composer: ExtractiveComposer | GroundedGenerator | None = None,
                 safety: EscalationPolicy | None = None, handoffs: HandoffSink | None = None,
                 tips: TipQueue | None = None, config: EngineConfig | None = None,
                 services: ServiceHub | None = None) -> None:
        self.store = store
        self.packs = sorted(packs or [], key=lambda p: (p.order, p.id))
        _PACK_LICENCE.update({f.id: p.license for p in self.packs for f in p.facts})
        pinned = COUNTRIES.get(((config.country if config else None) or "").upper())
        # Local numbers take the pinned country's code; with none pinned, a caller's country comes only from their number
        self.profiles = profiles if profiles is not None else ProfileStore(default_country_code=pinned.dial if pinned else None)
        self.composer = composer or ExtractiveComposer()
        self.safety = safety or EscalationPolicy()
        self.handoffs = handoffs if handoffs is not None else InMemoryHandoffs()
        self.tips = tips if tips is not None else TipQueue()
        self.config = config or EngineConfig()
        self.services = None
        if services is not None:
            self.use_services(services)

    def use_services(self, hub: ServiceHub) -> None:
        """Wire a service hub to this engine's packs and emergency numbers, then put it in use.

        Every way a hub reaches the engine goes through here, including a snapshot set swapped in while serving, so a
        service never answers without the pack facts and numbers it cites."""
        hub.ctx.store = self.store
        hub.ctx.numbers = self.numbers_for
        self.services = hub

    @classmethod
    def from_packs(cls, *paths: str | Path, snapshots: str | Path | SnapshotStore | None = "auto",
                   **kwargs) -> Engine:
        """Build an engine from packs. V2 services read snapshots from the given folder, or from the
        repository or installed copy when snapshots is "auto"; pass None to run with packs only (V1)."""
        packs = load_packs(*paths)
        store = ContextStore()
        for pack in packs:
            store.extend(pack.facts)
            # What people ask about is never a place ACE should ask after: armyworm, viwavijeshi, malaria
            add_known_words(w for f in pack.facts for w in (*f.keywords, *f.subjects, f.topic))
        if "services" not in kwargs and snapshots is not None:
            if isinstance(snapshots, SnapshotStore):
                snap_store = snapshots
            else:
                root = default_root() if snapshots == "auto" else Path(snapshots)
                snap_store = SnapshotStore(root) if root else None
            if snap_store is not None:
                kwargs["services"] = ServiceHub(snap_store)
        return cls(store, packs=packs, **kwargs)

    def numbers_for(self, queue: str, country: str | None) -> list[Contact]:
        """Verified numbers for a queue in one country, from the V1 emergency packs."""
        return contacts_for(queue, self._contact_facts(country), country) if country else []

    # ------------------------------------------------------------------ country and language

    def country_for(self, phone: str) -> str | None:
        """The pinned country, or the covered country of a caller's number."""
        if self.config.country:
            return self.config.country.upper()
        if phone.startswith(WEB_PREFIX):
            return web_country(phone)
        try:
            found = country_for_msisdn(normalize_msisdn(phone, self.profiles.default_country_code))
        except ValueError:
            return None
        return found.code if found else None

    def language_for(self, phone: str, text: str = "", explicit: str | None = None) -> str:
        profile = self.profiles.peek(phone)
        if explicit:
            return explicit
        if profile and profile.language:
            return profile.language
        country = self.country_for(phone)
        fallback = default_language(country, self.config.default_language)
        allowed = COUNTRIES[country].languages if country in COUNTRIES else None
        also = (readable(country) or ())[len(allowed or ()):]
        if not text:  # a menu choice or a tapped suggestion carries no words: keep the conversation's language
            return (profile.last_language if profile and profile.last_language else fallback)
        places = self._place_words(country)
        lang = detect_language(text, fallback, allowed, also, places)
        # An answer to ACE's own question, such as a county name, carries no language: keep the question's.
        if (profile and profile.pending_service and profile.pending_language
                and not carries_language(text, places)):
            return profile.pending_language
        # A conversation keeps its language until the person clearly writes in another one: a short follow-up such
        # as Zanzibar? or weather in Dodoma has too few words to show a language, so it is not answered in the
        # country's default language halfway through an English conversation.
        last = profile.last_language if profile else None
        if last and lang != last and not script_language(text, allowed) \
                and not has_marker(content(text, places, names=False), (lang,)):
            return last
        return lang

    def packs_for(self, country: str | None) -> list[ContextPack]:
        """Packs that hold at least one fact for the country; with no known country, packs with a fact that applies
        everywhere, so a caller from outside ACE's countries never browses another country's lines."""
        return [p for p in self.packs
                if any(not f.scope.countries or (country and country in f.scope.countries) for f in p.facts)]

    # ------------------------------------------------------------------ pipeline

    def handle(self, message: Message, budget: Budget | None = None) -> Reply:
        budget = budget or self.config.budgets.get(message.channel, CHANNEL_BUDGETS[Channel.API])
        text = " ".join(message.text.split())
        lang = self.language_for(message.sender, text, message.language)
        budget = self._fit_alphabet(budget, message.channel, lang)
        profile = self.profiles.record_inbound(message)
        country = self.country_for(message.sender)
        # Every model call for this message shares one time budget, from the start, so a webhook never waits on a
        # phrased answer, a follow-up reading and suggestions in a row beyond it
        deadline = time.monotonic() + getattr(self.composer, "talk_budget_s", 9.0)

        reply = (self._safety(text, lang, profile, message, country)
                 or self._context_safety(text, lang, profile, message, country)
                 or self._command(text, lang, profile, message, budget, country)
                 or self._danger_check(text, lang, profile, message, country, deadline)
                 or self._scam_auto(text, lang, message, budget, country)
                 or self._unread(text, lang, profile, message, budget, country)
                 or self._service(text, lang, profile, message, budget, country)
                 or self._answer(text, lang, profile, message, budget, country,
                                 compose_s=deadline - time.monotonic()))
        guessed = any(a.get("type") == "guessed_place" for a in reply.actions)
        if len(tokens(text)) == 1 and reply.kind is not ReplyKind.EMERGENCY and (
                reply.kind is ReplyKind.CLARIFY or guessed or (reply.kind is ReplyKind.ANSWER and not reply.actions)):
            # a one word message no service answered (Fogo!, Sumu, Wananiua, or Nitajiua taken for a place ACE does
            # not know after a weather question) is read for danger before a pack's answer, a question for the place or
            # a follow-up reading stands, since one word can share a fact's word or be read as a follow-up
            reply = self._danger_call(text, lang, profile, message, country, deadline) or reply
        urgent = next((a.get("line") for a in reply.actions if a.get("type") == "urgent_numbers"), None)
        if (self._generic_clarify(reply) or guessed) and self._converses(message) and self._talks(message,
                                                                                                   reply.language):
            reply = self._model_fallback(text, lang, profile, message, budget, country, guessed=guessed,
                                         deadline=deadline) or reply
        if urgent and reply.kind is not ReplyKind.EMERGENCY and urgent not in reply.text:
            # the urgent numbers of a child emergency the rail missed stay under whatever the model added
            room = max(0, budget.max_chars - len(urgent) - 1)
            reply.text = f"{truncate_words(reply.text, room)} {urgent}".strip() if room else urgent
        if self._generic_clarify(reply) and reply.kind is not ReplyKind.EMERGENCY:
            # Nothing ACE knows matched, and no model answered: a one word message (Nitajiua, I will kill myself) or
            # one in a language the model does not write is still read for danger, once
            reply = self._danger_call(text, lang, profile, message, country, deadline) or reply
        reply.actions = [a for a in reply.actions if a.get("type") != "guessed_place"]
        self._suggest(reply, text, profile, message, country, deadline=deadline)
        return self._finish(reply, text, lang, profile, message, budget)

    def _finish(self, reply: Reply, text: str, lang: str, profile: Profile, message: Message,
                budget: Budget) -> Reply:
        # Fold first: folding ŋ to ng or ɲ to ny lengthens the text, and the budget is for what is sent.
        reply.text = self._for_network(reply.text, message.channel, lang)
        if reply.kind is not ReplyKind.EMERGENCY and len(reply.text) > budget.max_chars:
            reply.text = truncate_words(reply.text, budget.max_chars)  # last line of defence
        profile.last_language = reply.language
        if reply.kind is ReplyKind.EMERGENCY:
            profile.context = []  # an emergency is never carried into the next turn or stored as context
        elif (reply.kind in (ReplyKind.ANSWER, ReplyKind.CLARIFY) and text
              and not any(a.get("type") == "command" for a in reply.actions)):
            # Commands, TIP text and Scam Shield verdicts are never kept as context or sent to a model later
            # a model's general answer is kept as its own role: the next follow-up may not take a place from it
            role = "model" if any(a.get("type") == "model_answer" for a in reply.actions) else "ace"
            profile.context = conversation.remember(conversation.remember(profile.context, "user", text), role,
                                                   reply.text)
        profile.suggested = None  # a new exchange: suggestions are read afresh
        profile.last_kind = reply.kind.value
        self.profiles.record_reply(profile, message.channel, reply.text)
        self.profiles.save(profile)
        return reply

    # ------------------------------------------------------------------ conversation

    def suggest_next(self, sender: str, channel: Channel) -> list[dict[str, str]]:
        """Suggestions read from the last exchange, asked for after the answer is on screen, so the answer never
        waits for them. Read once per exchange and kept, so asking again costs nothing. Empty when no model can run,
        the language is not one Gemini is documented to understand, or ACE's last reply was not an answer."""
        profile = self.profiles.peek(sender)
        if profile is None or len(profile.context) < 2 or channel not in SUGGESTING or profile.last_kind != "answer":
            return []
        if profile.suggested is not None:
            return profile.suggested
        (role_q, question), (role_a, answer) = profile.context[-2], profile.context[-1]
        lang = profile.last_language or "en"
        items: list[dict[str, str]] = []
        if (role_q == "user" and role_a in ("ace", "model") and self._talks(Message(channel, sender, ""), lang)
                and lang in conversation.GENERAL_LANGUAGES):
            try:
                raw = self.composer.provider.generate(conversation.SUGGEST_SYSTEM,
                                                      conversation.suggest_prompt(question, answer, lang),
                                                      getattr(self.composer, "talk_timeout_s", 6.0))
                items = [{"label": s, "text": s} for s in conversation.parse_suggestions(raw, question, lang)
                         if self._written_in(s, lang, None, short=True)]
            except Exception:  # noqa: BLE001
                items = []
        profile.suggested = items
        self.profiles.save(profile)
        return items

    @staticmethod
    def _converses(message: Message) -> bool:
        """A person reads this reply: SMS, WhatsApp, RCS or an app, and not a call to the API or MCP, whatever channel
        such a call names for its budget."""
        return message.channel in CONVERSING and (message.raw or {}).get("via") not in ("api", "mcp")

    def _context_safety(self, text: str, lang: str, profile: Profile, message: Message,
                        country: str | None) -> Reply | None:
        """The pregnancy rule of the safety rail on a short follow-up read with the person's last message, and with
        pregnancy when the conversation is about one, so bleeding now? after a pregnancy question is an emergency too.
        The handoff carries only what the person wrote this time."""
        if not profile.context or len(tokens(text)) > 10 or _not_her_sign_now(text):
            return None
        last_user = next((t for r, t in reversed(profile.context) if r == "user"), "")
        if last_user and not re.search(_SIGN_WORDS, text, re.I) and _not_her_sign_now(last_user):
            # the sign came from the last message, and that message was about something else: my cow is bleeding,
            # then I am pregnant, can I drink milk?
            return None
        context = SAFETY_CONTEXT.get(profile.pending_service or profile.last_service or "", "")
        wider = " ".join(p for p in (context, last_user, text) if p)
        if wider == text or self.safety.check(wider).queue != "maternal":
            # only a pregnancy read across turns: she took her pills after a malaria question, or he was beaten in the
            # final after a question about a club, is not an emergency; each rule's other parts need one message
            return None
        return self._safety(wider, lang, profile, message, country, said=text)

    def _danger_check(self, text: str, lang: str, profile: Profile, message: Message, country: str | None,
                      deadline: float) -> Reply | None:
        """Before ACE answers from its packs or services, on a channel a person reads, the model checks the message for
        danger the rail missed, since a threat can share a word with an unrelated fact (men with machetes at the gate
        once drew a tomato pest). One short call inside the message's time budget; ACE's own numbers if it says so.
        A one word message waits until ACE's services have read it, so Nakuru? costs no call, and is sent when no
        service, place or command took it (Nitajiua, I will kill myself; Sumu, poison), from handle."""
        if len(tokens(text)) < 2:
            return None  # read after ACE's own sources, and only if none of them knew the word
        return self._danger_call(text, lang, profile, message, country, deadline)

    def _danger_call(self, text: str, lang: str, profile: Profile, message: Message, country: str | None,
                     deadline: float) -> Reply | None:
        """One DANGER_SYSTEM call for a message, at most once, on a channel a person reads, in any language."""
        if ((message.raw or {}).get("danger_checked") or not self._converses(message)
                or not self._reads(message) or deadline - time.monotonic() < 1.0):
            return None
        message.raw = {**(message.raw or {}), "danger_checked": True}
        try:
            raw = self.composer.provider.generate(conversation.DANGER_SYSTEM, f"Message: {text}",
                                                  min(getattr(self.composer, "talk_timeout_s", 6.0),
                                                      deadline - time.monotonic()))
        except Exception:  # noqa: BLE001  a model failure leaves ACE's own reply
            return None
        kind = conversation.emergency_kind(raw)
        return self._danger(text, kind, lang, profile, message, country) if kind else None

    def _reads(self, message: Message) -> bool:
        """True when a model can read this message for danger. The danger check reads every language: it writes no
        text, only a kind, and a sticky language is no guide to one message (after a Wolof message, il va me tuer is
        French, and three words are too few to tell). ACE's own reviewed sentences and checked numbers answer."""
        return self._talks(message)

    def _talks(self, message: Message, lang: str | None = None) -> bool:
        """True when a model is configured and switched on, the channel can wait for it and, when a language is
        given, Gemini is documented to understand it."""
        return (isinstance(self.composer, GroundedGenerator) and message.channel not in EXTRACTIVE_ONLY
                and (lang is None or lang in conversation.MODEL_LANGUAGES))

    @staticmethod
    def _generic_clarify(reply: Reply) -> bool:
        """ACE's own no checked guidance reply, not a service asking for a place or a crop."""
        return reply.kind is ReplyKind.CLARIFY and not any(a.get("type") == "service" for a in reply.actions)

    def _model_fallback(self, text: str, lang: str, profile: Profile, message: Message, budget: Budget,
                        country: str | None, guessed: bool = False, deadline: float | None = None) -> Reply | None:
        """No source matched. First read the message as a follow-up and answer the standalone question from ACE's
        sources; failing that, answer from the model's general knowledge, labelled as not checked by ACE. Every model
        call in one message shares one time budget."""
        provider = self.composer.provider
        if deadline is None:
            deadline = time.monotonic() + getattr(self.composer, "talk_budget_s", 9.0)

        def left() -> float:
            return min(getattr(self.composer, "talk_timeout_s", 6.0), deadline - time.monotonic())

        original = text
        if profile.context and left() >= 1.0:
            try:
                raw = provider.generate(conversation.REWRITE_SYSTEM,
                                        conversation.rewrite_prompt(profile.context, text), left())
            except Exception:  # noqa: BLE001  a model failure leaves ACE's own reply
                raw = ""
            standalone = conversation.parse_rewrite(raw, text)
            # two spaces keep the turns apart; a model's own general answer is not something ACE or the person said
            said = "  ".join([text, *(t for r, t in profile.context if r != "model")])
            person = "  ".join([text, *(t for r, t in profile.context if r == "user")])  # what the person wrote
            if standalone and (self._invents_place(standalone, said, country)
                               or conversation.rewrite_unsafe(standalone, person, said)):
                standalone = None  # a model may carry a place or a number forward, never add one
            if standalone:
                # The first reading may have left ACE waiting for a place (What about Malaria? read as one): the
                # clearer question is read afresh, and the wait comes back only if it finds nothing.
                waiting = (profile.pending_service, profile.pending_text, profile.pending_asked,
                           profile.pending_language)
                profile.pending_service, profile.pending_text, profile.pending_asked = None, "", False
                retry = (self._safety(standalone, lang, profile, message, country, said=original)
                         or self._service(standalone, lang, profile, message, budget, country)
                         or self._answer(standalone, lang, profile, message, budget, country,
                                         compose_s=left()))
                invented = next((a.get("data", {}).get("unknown_place") for a in retry.actions
                                 if isinstance(a.get("data"), dict)), None)
                if invented and not set(tokens(invented)) <= set(tokens(said)):
                    retry = None  # the model named a place ACE does not know, which the person never named
                if retry is not None and (retry.kind in (ReplyKind.ANSWER, ReplyKind.EMERGENCY) or (
                        retry.kind is ReplyKind.CLARIFY and not self._generic_clarify(retry))):
                    # the phone shows what ACE understood only where the model's words may reach a person
                    shown = standalone if lang in conversation.GENERAL_LANGUAGES else None
                    retry.actions = [*retry.actions, {"type": "followup", "understood": shown}]
                    return retry
                (profile.pending_service, profile.pending_text, profile.pending_asked,
                 profile.pending_language) = waiting
                if guessed and self._names_a_place(standalone, said, country):
                    return None  # the model read a place too: ACE says it does not know it
                text = standalone  # answer the clearer question from general knowledge
            elif guessed:
                return None
        elif guessed:
            return None
        on_whatsapp = (message.raw or {}).get("via") == "whatsapp"
        general = (self.config.general_answers and lang in conversation.GENERAL_LANGUAGES
                   and not (on_whatsapp and not self.config.general_answers_whatsapp)
                   and not conversation.asks_about_medicine(f"{original} {text}"))  # a medicine: never a model's dose
        if left() < 1.0:
            return None
        if not general:
            # No general answer here, but the model still checks for danger the rail missed (DANGER_SYSTEM), unless
            # it already did before ACE looked in its packs
            return self._danger_call(original, lang, profile, message, country, deadline)
        try:
            raw = provider.generate(conversation.KNOWLEDGE_SYSTEM,
                                    conversation.knowledge_prompt(profile.context, text, lang, country,
                                                                  budget.max_chars), left())
        except Exception:  # noqa: BLE001
            return None
        message.raw = {**(message.raw or {}), "danger_checked": True}  # the knowledge prompt carries the danger rule
        kind = conversation.emergency_kind(raw)
        if kind:  # the model read danger the rail missed: ACE's own numbers, no model text
            return self._danger(original, kind, lang, profile, message, country)
        topics = ", ".join(self.topic_labels(lang, country)) or "help"
        label = conversation.label_sentence(say("clarify", lang, topics=topics), topics)
        answer = conversation.parse_knowledge(raw, budget.max_chars - len(label) - 1, lang)
        if not answer or not self._written_in(answer, lang, country):
            return None
        model = getattr(provider, "model", "a model")
        source = f"General knowledge from {model}, not checked by ACE"
        profile.last_service, profile.last_fact_ids, profile.last_query = None, [], None
        profile.last_sources, profile.last_topic = [source], None
        return Reply(f"{label} {answer}", ReplyKind.ANSWER, lang,
                     [Citation(fact_id="model", source=source, review_status="unreviewed")],
                     actions=[{"type": "model_answer", "checked": False}])

    def _names_a_place(self, standalone: str, said: str, country: str | None) -> bool:
        """True when a rewritten question still asks about a place ACE does not know (What is the weather in Gotham?),
        so the follow-up was a place after all. Is there malaria in Nakuru? names a known place and is a question."""
        if self.services is None or not country:
            return False
        return unknown_place(standalone) is not None and self.services.places.find(standalone, country) is None

    def _invents_place(self, standalone: str, said: str, country: str | None) -> bool:
        """True when a rewritten question names a place that neither the message nor the kept conversation named,
        whole or in part (the islands? is never Zanzibar or Pemba): a model may carry a place forward, never choose
        one."""
        if self.services is None or not country:
            return False
        places = self.services.places
        heard = set(tokens(said))
        place = places.find(standalone, country)
        if place is not None:
            # what was said, read the way find reads it too (Amharic and Shona prefixes: muHarare, በአዲስ አበባ)
            known = places.named_in(said, country) | {p.code for p in (places.find(part, country)
                                                                        for part in said.split("  ")) if p}
            if place.code not in known:
                return True
        for word in re.findall(r"[^\W\d_][\w'’-]*", standalone):
            folded = tokens(word)
            if not folded or folded[0] in heard or len(word) < 4:
                continue
            if places.find(word, country) is not None or places.candidates(word, country):
                return True
        named = unknown_place(standalone)
        return bool(named) and not set(tokens(named)) <= heard

    def _written_in(self, answer: str, lang: str, country: str | None, short: bool = False) -> bool:
        """A general answer must be in the language its label is in, read among every language a model writes:
        a Portuguese or English answer under a Swahili label is dropped, not shown. A short suggestion with no sign
        of a language reads as the reply's own."""
        unknown = "zz"  # no sign of any language: decided below
        everywhere = detect_language(answer, unknown, tuple(sorted(conversation.MODEL_LANGUAGES)))
        if everywhere == lang:
            return True
        if everywhere in conversation.GENERAL_LANGUAGES:
            return False  # an English answer under a Portuguese label
        # a Portuguese answer read as Afrikaans is still Portuguese among the languages a model writes in
        among = detect_language(answer, unknown, tuple(sorted(conversation.GENERAL_LANGUAGES)))
        return among == lang or (short and among == unknown)

    def _danger(self, text: str, kind: str, lang: str, profile: Profile, message: Message,
                country: str | None) -> Reply:
        """The country's checked numbers when the model, not the rail, saw danger: for the kind it named, or for
        both an attack and a medical emergency when it named none ACE knows. The handoff carries the person's words,
        and the conversation is cleared as for any emergency."""
        facts = self._contact_facts(country)
        queue = "health_urgent" if kind == "unknown" else kind
        contacts = contacts_for(queue, facts, country)
        if queue == "gbv":  # an attack or a break-in: the emergency and police lines, not the support helplines
            contacts = [c for c in contacts if "emergency" in c.queues or "police" in c.label.casefold()] or contacts
        if kind == "unknown":
            police = [c for c in contacts_for("gbv", facts, country)
                      if "emergency" in c.queues or "police" in c.label.casefold()]
            if contacts:  # medical numbers and police lines, both
                seen = {c.number for c in contacts}
                contacts += [c for c in police if c.number not in seen]
            elif police:
                # no medical number in this country (Congo, Togo): the violence reply with its police and emergency
                # lines, so a medical sentence never borrows a police number and the person still gets a number
                queue, contacts = "gbv", police
        # where a country publishes no number for a medical kind the model named, the reply says to call the local
        # emergency number or go to a health facility, and never borrows the police line for a medical sentence
        numbers = {c.number for c in contacts}
        cited = [f for f in facts if f.topic == "emergency_contacts" and any(c.number in numbers for c in f.contacts)]
        _raise(self.handoffs, queue, profile.key, text, message.channel.value, country)
        return Reply(text=emergency_text(queue, contacts, lang), kind=ReplyKind.EMERGENCY, language=lang,
                     escalated=True, escalation_queue=queue, citations=_cite(cited))

    def _suggest(self, reply: Reply, text: str, profile: Profile, message: Message, country: str | None,
                 deadline: float | None = None) -> None:
        """Offer the next questions after an answer: read from the person's intent by a model where one can run,
        otherwise two services for the same place."""
        if message.channel in EXTRACTIVE_ONLY:
            return
        choices = next((a.get("data", {}).get("choices") for a in reply.actions
                        if a.get("type") == "service" and isinstance(a.get("data"), dict)), None)
        if reply.kind is ReplyKind.CLARIFY and choices:  # Zanzibar? each of its regions, one tap away
            reply.actions = [*reply.actions, {"type": "suggestions",
                                              "items": [{"label": c, "text": c, "choice": "1"} for c in choices]}]
            return
        if reply.kind is not ReplyKind.ANSWER:
            return
        items: list[dict[str, str]] = []
        deferred = bool((message.raw or {}).get("defer_suggestions"))  # the web phone asks for them separately
        timeout = getattr(self.composer, "talk_timeout_s", 6.0)
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if (message.channel in SUGGESTING and self._converses(message) and not deferred and timeout >= 1.0
                and self._talks(message, reply.language) and reply.language in conversation.GENERAL_LANGUAGES):
            try:
                raw = self.composer.provider.generate(conversation.SUGGEST_SYSTEM,
                                                      conversation.suggest_prompt(text, reply.text, reply.language),
                                                      timeout)
                items = [{"label": s, "text": s}
                         for s in conversation.parse_suggestions(raw, text, reply.language)
                         if self._written_in(s, reply.language, country, short=True)]
            except Exception:  # noqa: BLE001  suggestions are never worth an error
                items = []
        if not items and self.services is not None:
            service = next((a.get("service") for a in reply.actions if a.get("type") == "service"), None)
            if service:
                items = [{"label": n["label"], "service": n["service"]}
                         for n in self.services.next_steps(service, country, reply.language)]
        if items:
            reply.actions = [*reply.actions, {"type": "suggestions", "items": items}]

    @staticmethod
    def _fit_alphabet(budget: Budget, channel: Channel, lang: str) -> Budget:
        """Shrink SMS, RCS and USSD budgets for languages whose script needs UCS-2 (Arabic, Amharic)."""
        if budget.fitted:  # the USSD app sizes its budget from the screen limit, which already counts the alphabet
            return budget
        scaled = encoding.scale(budget.max_chars, channel.value, lang)
        return budget if scaled == budget.max_chars else replace(budget, max_chars=scaled)

    @staticmethod
    def _for_network(text: str, channel: Channel, lang: str) -> str:
        """Keep Latin script SMS and USSD replies in the GSM alphabet, so they keep their full length."""
        return encoding.gsm_fold(text) if channel in (Channel.SMS, Channel.USSD) else text

    def ask(self, text: str, sender: str | None = None, channel: Channel = Channel.API,
            language: str | None = None) -> Reply:
        """Convenience for scripts, notebooks and tests. Pass the caller's number, or pin a country in the
        config; with neither, ACE answers as for a caller outside its 34 countries."""
        if sender is None:
            pinned = COUNTRIES.get((self.config.country or "").upper())
            sender = f"+{pinned.dial}700000000" if pinned else "+888700000000"
        return self.handle(Message(channel=channel, sender=sender, text=text, language=language))

    # ------------------------------------------------------------------ stages

    def _safety(self, text: str, lang: str, profile: Profile, message: Message,
                country: str | None, said: str | None = None) -> Reply | None:
        """The safety rail. said is what the person wrote, when text is wider than that (the conversation around a
        follow-up, or a follow-up a model read into a full question): the handoff carries only the person's words."""
        decision = self.safety.check(text)
        if not decision.escalate or decision.queue is None:
            return None
        if not (message.language or profile.language):  # a chosen language is kept, in an emergency too
            lang = alarm_language(text, lang, readable(country))
        facts = self._contact_facts(country)
        contacts = contacts_for(decision.queue, facts, country)
        numbers = {c.number for c in contacts}
        cited = [f for f in facts if f.topic == "emergency_contacts"
                 and any(c.number in numbers for c in f.contacts)]
        _raise(self.handoffs, decision.queue, profile.key, said if said is not None else text, message.channel.value,
               country)
        return Reply(
            text=emergency_text(decision.queue, contacts, lang), kind=ReplyKind.EMERGENCY, language=lang,
            escalated=True, escalation_queue=decision.queue, citations=_cite(cited),
        )

    def _command(self, text: str, lang: str, profile: Profile, message: Message,
                 budget: Budget, country: str | None) -> Reply | None:
        cmd = parse_command(text)
        if (cmd is not None and cmd.name in LANGUAGE_COMMANDS and profile.pending_service and self.services is not None
                and self.services.resolve_place(text, country) is not None):
            cmd = None  # Somali answering ACE's region question in Ethiopia is a place, not a language switch
        if cmd is not None and cmd.name == "tip" and not self.config.tips:
            cmd = None
        if cmd is None:
            # A greeting or an empty message gets the help text; a bare place name, such as Oyo, answering ACE's own
            # question goes on to that question, even when the name is also a common word.
            if not terms(text) and not (profile.pending_service and self.services is not None
                                        and self.services.resolve_place(text, country) is not None):
                return self._marked(self._help(lang, budget))
            return None
        return self._marked(self.run_command(cmd, lang, profile, message, budget, country))

    @staticmethod
    def _marked(reply: Reply) -> Reply:
        """A command's reply (MORE, SOURCES, HELP): never kept as an exchange or sent to a model later."""
        reply.actions = [*reply.actions, {"type": "command"}]
        return reply

    def _unread(self, text: str, lang: str, profile: Profile, message: Message, budget: Budget,
                country: str | None) -> Reply | None:
        """A message in a language ACE does not speak gets told so, in the caller's country language, with the
        languages ACE reads there and the country's emergency numbers, instead of an answer in a language its
        writer may not read.

        A person who chose a language, a message that says its language, and the answer to a question ACE just
        asked are always read."""
        if profile.language or message.language or profile.pending_service:
            return None
        offered = COUNTRIES[country].languages if country in COUNTRIES else None
        places = self._place_words(country)
        also = (readable(country) or ())[len(offered or ()):]
        if unread_language(text, offered, places, also) is None:
            return None
        if not confirmed_by(self.config.language_identifier, text, readable(country)):
            return None
        reply_lang = offered[0] if offered else self.config.default_language
        codes = list(offered or (reply_lang,))
        if len(codes) == 1 and "en" not in codes:
            codes.append("en")  # ACE reads English in every country, so a list of one is never all it offers
        names = [i18n.native_name(code) for code in codes]
        listing = _listing(names, reply_lang)
        # The lines the safety rail would give for an urgent health message, so a person in danger who writes in any
        # language still has a number to call; the country's emergency lines come first.
        urgent = contacts_for("health_urgent", self._contact_facts(country), country)[:3]
        numbers = format_numbers(urgent, reply_lang)
        base = self.config.budgets.get(message.channel, CHANNEL_BUDGETS[Channel.API]).max_chars
        coded = _listing([c.upper() for c in codes], reply_lang)
        # Names first; on a small screen the codes, which LANG understands; on the smallest, the codes alone, so the
        # languages ACE reads and the numbers to call always both reach the person.
        for unread in (say("unread", reply_lang, languages=listing), say("unread", reply_lang, languages=coded),
                       f"{coded}."):
            script_lang = reply_lang if encoding.is_gsm7(encoding.gsm_fold(f"{unread} {numbers}")) else "ar"
            room = encoding.scale(base, message.channel.value, script_lang) - len(numbers) - 1
            if len(unread) <= room:
                break
        return self._system(f"{truncate_words(unread, room)} {numbers}", reply_lang)

    def _place_words(self, country: str | None) -> frozenset[str]:
        """Folded words of the caller's country's place names, so a list of towns is not read as a language."""
        if not country or self.services is None:
            return frozenset()
        cache = self.__dict__.setdefault("_place_word_cache", {})
        if country not in cache:
            words: set[str] = set()
            for rec in self.services.places.areas(country):
                for name in [rec.get("name", ""), *rec.get("aliases", [])]:
                    words.update(t for t in tokens(name) if len(t) > 3)  # not de, du, le or of
            cache[country] = frozenset(words)
        return cache[country]

    def _place_terms(self, country: str | None) -> frozenset[str]:
        """The caller's place names and country name as the index stems them: Machakos, Murang'a, Kenya. A place
        is where a question is asked from, never what it asks about."""
        if not country:
            return frozenset()
        cache = self.__dict__.setdefault("_place_term_cache", {})
        if country not in cache:
            words = set(self._place_words(country))
            names = [COUNTRIES[country].name] if country in COUNTRIES else []
            if self.services is not None:
                names += [n for rec in self.services.places.areas(country)
                          for n in [rec.get("name", ""), *rec.get("aliases", [])]]
            words.update(t for n in names for t in terms(n, drop_stopwords=False) if len(t) > 3)
            cache[country] = frozenset(words)
        return cache[country]

    def _help(self, lang: str, budget: Budget) -> Reply:
        full = budget.max_chars >= 250 and self.config.tips  # the full help offers TIP; the short one does not
        return self._system(say("help" if full else "help_short", lang), lang)

    def run_command(self, cmd: Command, lang: str, profile: Profile, message: Message,
                    budget: Budget, country: str | None = None) -> Reply:
        if cmd.name == "help":
            return self._help(lang, budget)
        if cmd.name == "forget":
            self.tips.forget(profile.key)
            self.profiles.forget(message.sender)
            return self._system(say("forgotten", lang), lang, end=True)
        if cmd.name == "stop":
            profile.opted_out = True
            return self._system(say("stopped", lang), lang, end=True)
        if cmd.name in LANGUAGE_COMMANDS:
            profile.language = LANGUAGE_COMMANDS[cmd.name]
            return self._system(say(cmd.name, profile.language), profile.language)
        if cmd.name == "language":
            menu = COUNTRIES[country].languages if country in COUNTRIES else None
            text = say("language", lang, menu)
            # On a small screen the list itself is the message: every code in it works with LANG.
            return self._system(text if len(text) <= budget.max_chars else language_menu(menu), lang)
        if cmd.name == "tip":
            if not cmd.arg:
                return self._system(say("tip_usage", lang), lang)
            self.tips.submit(Tip(profile.key, cmd.arg, message.channel.value, lang))
            return self._system(say("tip_thanks", lang), lang)
        if cmd.name == "scam":
            if not cmd.arg:
                return self._system(say("scam_usage", lang), lang)
            return self.scam_reply(analyse(cmd.arg, message.raw.get("forwarded_from")), lang, budget, country)
        if cmd.name in ("sources", "more") and not profile.last_fact_ids and profile.last_sources:
            # After a service answer there are no more facts to give: both name the data it came from
            body = "; ".join(src if not budget.short else src.split(" (http")[0] for src in profile.last_sources)
            return Reply(truncate_words(body, budget.max_chars), ReplyKind.SYSTEM, lang)
        if cmd.name == "sources":
            facts = [f for f in (self.store.get(i) for i in profile.last_fact_ids) if f]
            if not facts:
                return self._system(say("no_sources", lang), lang)
            body = "; ".join(f"{f.source} ({f.source_url})" if f.source_url and not budget.short
                             else f.source for f in facts)
            return Reply(truncate_words(body, budget.max_chars), ReplyKind.SYSTEM, lang, _cite(facts))
        if cmd.name == "more":
            if not profile.last_query:
                return self._system(say("no_sources", lang), lang)
            return self._answer(profile.last_query, lang, profile, message, budget, country,
                                exclude=set(profile.last_fact_ids))
        return self._help(lang, budget)

    def _scam_auto(self, text: str, lang: str, message: Message, budget: Budget,
                   country: str | None) -> Reply | None:
        report = analyse(text, message.raw.get("forwarded_from"))
        if report.verdict is Verdict.LIKELY_SCAM:
            return self.scam_reply(report, lang, budget, country)
        return None

    def _service(self, text: str, lang: str, profile: Profile, message: Message, budget: Budget,
                 country: str | None) -> Reply | None:
        """V2 decision services: rain, warnings, facilities, prices, pregnancy checks and crop problems."""
        if self.services is None:
            return None
        sid = detect(text)
        pending = profile.pending_service
        asked = text
        place = None
        if sid is None and pending and pending not in PLACE_SERVICES:
            sid, asked = pending, f"{profile.pending_text} {text}".strip()  # weeks or a crop for the waiting service
        elif sid is None and pending:
            # ACE asked for a place. The answer alone decides it, never the question joined to it: North Pemba after
            # What about Zanzibar? is North Pemba, though the joined text also holds Zanzibar North.
            place = self.services.resolve_place(text, country, message.location)
            if place is not None:
                sid, asked = pending, f"{profile.pending_text} {text}".strip()
            else:
                options = self.services.places.candidates(text, country) if country else []
                if len(options) >= 2:  # a part of several names: offer each, and keep waiting
                    refusal = self.services.choice(pending, country, self.services.typed_name(text, options), options)
                    return Reply(truncate_words(refusal.text.get(lang) or refusal.text["en"], budget.max_chars),
                                 ReplyKind.CLARIFY, lang, actions=[{"type": "service", "service": pending,
                                                                    "preview": True, "outcome": "needs_place",
                                                                    "data": refusal.data}])
                name = None if profile.pending_asked else (self.services.follow_up_unknown(text) or bare_name(text)
                                                            or answered_name(text))
                if name and not self.services.follow_up_detail(text, pending):
                    profile.pending_asked = True  # a place ACE does not know: say so, ask again once
                    refusal = needs_named_place(pending, country, name)
                    return Reply(truncate_words(refusal.text.get(lang) or refusal.text["en"], budget.max_chars),
                                 ReplyKind.CLARIFY, lang, actions=[{"type": "service", "service": pending,
                                                                    "preview": True, "outcome": "needs_place",
                                                                    "data": refusal.data}])
                profile.pending_service, profile.pending_text, profile.pending_asked = None, "", False
                pending = None  # not a place: read it as a follow-up or a new question below
        guessed = False
        if sid is None and self.services.follow_up_detail(text, profile.last_service):
            sid = profile.last_service  # and tomorrow? and beans? The same service and place, one detail changed
        elif (sid is None and profile.last_service in PLACE_SERVICES
                and (self.services.follow_up_place(text, country) is not None
                     or self.services.follow_up_choice(text, country))):
            sid = profile.last_service  # What about Nakuru? Et à Kolda ? A follow-up that names another place
        elif sid is None and profile.last_service in PLACE_SERVICES and self.services.follow_up_unknown(text):
            # What about Gotham? reads as a place ACE does not know, but What about Malaria? reads the same way: a
            # model, where one runs, reads it with the conversation before ACE says it does not know the place
            sid, guessed = profile.last_service, unknown_place(text) is None
        if sid is None:
            return None
        reply = self._service_reply(sid, asked, lang, profile, message, budget, country, pending=pending, place=place)
        if guessed and reply.kind is ReplyKind.CLARIFY:
            reply.actions = [*reply.actions, {"type": "guessed_place"}]
        return reply

    def run_service(self, service_id: str, message: Message, budget: Budget | None = None,
                    params: dict | None = None) -> Reply:
        """Run one named V2 service, for menus and the API. The safety rail still runs first."""
        if self.services is None:
            raise RuntimeError("this engine has no snapshots, so V2 services are off")
        budget = budget or self.config.budgets.get(message.channel, CHANNEL_BUDGETS[Channel.API])
        text = " ".join(message.text.split())
        lang = self.language_for(message.sender, text, message.language)
        budget = self._fit_alphabet(budget, message.channel, lang)
        profile = self.profiles.record_inbound(message)
        country = self.country_for(message.sender)
        # A menu screen sets the context a message would otherwise carry: "bleeding" typed on the
        # pregnancy screen is a pregnancy emergency, so the safety rail sees it that way.
        context = SAFETY_CONTEXT.get(service_id, "")
        reply = (self._safety(f"{context} {text}".strip(), lang, profile, message, country)
                 or self._service_reply(service_id, text, lang, profile, message, budget, country,
                                        pending=service_id, params=params))
        # A tapped service is remembered under its title, so the next suggestions follow from it too
        titles = SERVICE_TITLES.get(service_id, {})
        asked = text or titles.get(lang) or titles.get("en") or service_id
        self._suggest(reply, asked, profile, message, country)
        return self._finish(reply, asked, lang, profile, message, budget)

    def _service_reply(self, sid: str, asked: str, lang: str, profile: Profile, message: Message, budget: Budget,
                       country: str | None, pending: str | None = None, params: dict | None = None,
                       place=None) -> Reply:
        run = self.services.run(sid, asked, country, lang, budget.max_chars, location=message.location,
                                remembered=profile.last_place, params=params, place=place)
        result = run.result
        if run.place is not None:
            profile.last_place = (run.place.country, run.place.code)
        if not run.ok and result.reason in ("needs_place", "needs_crop", "needs_weeks") and pending != sid:
            profile.pending_service, profile.pending_text, profile.pending_language = sid, asked, lang
            profile.pending_asked = False
        else:
            profile.pending_service, profile.pending_text, profile.pending_asked = None, "", False
        if run.ok:
            profile.last_service = sid
            profile.last_fact_ids, profile.last_query = [], None
            profile.last_sources = [c.source + (f" ({c.source_url})" if c.source_url else "") for c in result.citations]
        action = {"type": "service", "service": sid, "preview": result.preview, "outcome":
                  "answer" if run.ok else result.reason, "data": result.data}
        if run.ok:
            action["data_date"] = result.data_date
            action["confidence"] = result.confidence
        kind = ReplyKind.ANSWER if run.ok else ReplyKind.CLARIFY
        return Reply(run.text(lang), kind, lang, list(result.citations), actions=[action])

    def _answer(self, text: str, lang: str, profile: Profile, message: Message, budget: Budget,
                country: str | None, exclude: set[str] | None = None, compose_s: float | None = None) -> Reply:
        """Answer from the packs. compose_s is the time left for a model to phrase the answer when a follow-up has
        already spent part of the message's budget: under two seconds, ACE's own extractive answer is sent."""
        exclude = exclude or set()
        topic = profile.last_topic if exclude else None
        query = ContextQuery(
            text=None if exclude else text, vertical=topic[0] if topic else None,
            topic=topic[1] if topic else None, prefer_kind="action" if wants_action(text) else None,
            location=message.location or profile.last_location, country=country,
            month=message.received_at.month if isinstance(message.received_at, datetime) else None,
            language=lang, min_review=self.config.min_review,
            include_verified=self.config.include_verified, limit=budget.max_facts + len(exclude) + 4,
        )
        scored = [s for s in self.store.query(query) if s.fact.id not in exclude
                  # with no known country, a fact for one country, and its numbers, is for someone else
                  and (country is not None or not s.fact.scope.countries)]
        places = self._place_terms(country)
        if scored and not exclude and (_PERSON_HEALTH.search(text) or _tells_of_violence(text)) and not (
                _crops_named(text) or _content_terms(text) & _MANY_CROPS):
            # a pregnancy, a baby, a child or an attack on a person is never answered by a crop fact: I am eight
            # months pregnant and my head hurts and I see spots is not about armyworm larvae with spots on the head
            scored = [s for s in scored if s.fact.vertical != "agriculture"]
        emergency = not exclude and country is not None and _asks_for_emergency(text)
        if emergency:
            # I need an ambulance, nahitaji polisi, help: the country's emergency numbers, the line for every
            # emergency first, then any line the message names (1199 for an ambulance in Kenya)
            lines = [s for s in self.store.query(replace(query, text=None, vertical="safety", topic="emergency_contacts"))
                     if country in s.fact.scope.countries]
            national = [s for s in lines if s.fact.id.endswith("/national-emergency")]
            named = [s for s in lines if s not in national and self.store.shared(s.fact.id, text) & _SERVICE_TERMS]
            if national or named:
                scored = national + named
        if not exclude and not emergency and country is not None and _CHILD_HARM.search(text) \
                and not _STUDY.search(text):
            helplines = [s for s in self.store.query(replace(query, text=None, vertical="safety",
                                                             topic="emergency_contacts"))
                         if country in s.fact.scope.countries
                         and "child_protection" in {q for c in s.fact.contacts for q in c.queues}]
            if helplines:
                scored, emergency = helplines, True  # answered from these lines, like a request for help
        planting = not exclude and not emergency and _asks_when_to_plant(text, places, self.store.known)
        if planting:
            # When should I plant maize in Kiambu? or coffee? is answered by the country's rain seasons, which hold
            # for any crop that waits for the rains, never by a pest or a disease of the crop named
            scored = [s for s in self.store.query(replace(query, text=None, vertical="climate", topic="seasons"))
                      if country is not None and country in s.fact.scope.countries]
        dropped_critical = False
        if not exclude and not emergency and _about_a_child(text):
            # my child has fever, mtoto ana homa: the danger signs of pregnancy are not about a child
            kept = [s for s in scored if not {"pregnancy", "postpartum"} & set(s.fact.subjects)]
            if not _asks_for_help(text):  # nor is a child helpline the answer to a child's fever
                kept = [s for s in kept if s.fact.topic != "emergency_contacts"]
            # the answer 2.4.2 gave was a safety fact with its numbers: they stay, without the pregnancy's words
            dropped_critical = bool(scored) and scored[0] not in kept and (
                scored[0].fact.safety_critical or scored[0].fact.topic == "emergency_contacts") \
                and bool(self.store.shared(scored[0].fact.id, text) - _CHILD_TERMS)  # fever: a sign, not son for soon
            if scored and scored[0] not in kept and kept and kept[0].fact.vertical != scored[0].fact.vertical:
                kept = []  # my child has worms is never answered with armyworm because the health facts went
            scored = kept
        if scored and not exclude and not planting and not emergency:
            # The answer starts from the best fact that is about what was asked, among the first three: one that shares
            # only a word or a generic word, or is about another crop, is passed over (the baby kicked me all night is
            # answered by baby movements, not by the antenatal schedule it shares weeks with). One further down must share
            # two telling words, so how do I take care of tomatoes is not answered by a tomato pest. If none fits, ACE
            # says so
            crops = _crops_named(text)
            def fits(i: int, s: ScoredFact) -> bool:
                other_crop = bool(crops) and s.fact.vertical == "agriculture" and not crops & set(s.fact.subjects)
                # a fact about another crop answers only through what holds for the crops named: fall armyworm in my
                # sorghum, PICS bags for beans; never when to harvest beans from the maize harvest facts, nor how to
                # store onions from drying maize
                if other_crop and not _holds_across(self.store.shared(s.fact.id, text), crops):
                    return False
                # where it holds (aflatoxin in peanuts), the crop named is context, not a second subject the fact
                # fails to share
                around = places | _words_terms(n for c in crops for n in _CROP_NAMES[c]) if other_crop else places
                return self.store.on_topic(s.fact.id, text, around, strict=i > 0)
            first = next((i for i, s in enumerate(scored[:3]) if fits(i, s)), None)
            # the facts after the first that fits are kept only if they fit too, so a fact just passed over is never
            # composed into the reply
            scored = [] if first is None else [scored[first]] + [
                s for s in scored[first + 1:] if fits(1, s)]
        if not scored:
            if exclude:
                return self._system(say("no_more", lang), lang)
            if dropped_critical:
                return self._clarify_with_urgent(lang, country, budget)
            if not exclude and _URGENT_BODY.search(text):
                # my father fell from the roof and is bleeding: no fact answers it, so ACE says so and adds the urgent
                # health lines; never an emergency reply, which only the rail and the model's danger check give
                return self._clarify_with_urgent(lang, country, budget)
            if not exclude and _tells_of_violence(text):
                # a man with a gun in the compound, he says he will kill me: no fact answers it, so ACE says so and
                # adds the emergency and police lines. Phrase rules also fire on idioms (these school fees will
                # kill me), so this is never an emergency reply; the safety rail and the model's danger check decide
                # that, and 2.4.2 and 2.5.0b1 gave these numbers only through an unrelated pregnancy fact
                return self._clarify_with_urgent(lang, country, budget, queue="gbv")
            return self._clarify(lang, country)
        results = coherent(scored)

        human_line = ""
        contacts: list[Contact] = []
        critical = [f for f in results[: budget.max_facts] if f.safety_critical]
        if critical:
            contacts = self.contacts_for_facts(critical, country)
            if contacts:
                human_line = format_numbers(contacts, lang)
        room = Budget(budget.max_chars - (len(human_line) + 1 if human_line else 0), budget.short,
                      budget.max_facts)
        if self._talks(message, lang) and (compose_s is None or compose_s >= 2.0):
            # a model phrases cited facts only in a language Gemini is documented to read, and within the budget
            if compose_s is None:
                composed = self.composer.compose(results, lang, room, question=text)
            else:
                composed = self.composer.compose(results, lang, room, question=text, timeout_s=compose_s)
        elif isinstance(self.composer, GroundedGenerator):  # USSD, voice and other languages: no model
            composed = self.composer.fallback.compose(results, lang, room)
        else:
            composed = self.composer.compose(results, lang, room)
        if human_line:  # do not repeat numbers the answer already gives
            remaining = [c for c in contacts if c.number not in composed.text]
            human_line = format_numbers(remaining, lang) if remaining else ""
        body = f"{composed.text} {human_line}".strip()

        if not exclude:
            profile.last_query = text
        profile.last_fact_ids = list(exclude | {f.id for f in composed.used})
        profile.last_sources, profile.last_service = [], None
        if composed.used:
            profile.last_topic = (composed.used[0].vertical, composed.used[0].topic)
        return Reply(body, ReplyKind.ANSWER, composed.language, _cite(composed.used))

    # ------------------------------------------------------------------ helpers

    def contacts_for_facts(self, facts: list[ContextFact], country: str | None) -> list[Contact]:
        """Numbers to show with safety critical facts: the fact's own lines when they belong to the
        caller's country, plus the caller's national lines for the fact's refer_queue."""
        out: list[Contact] = []
        for f in facts:
            if not f.scope.countries or (country and f.scope.countries == (country,)):
                out.extend(f.contacts)
            if f.refer_queue:
                out.extend(contacts_for(f.refer_queue, self._contact_facts(country), country))
        return self._canonical(out, country)

    def scam_reply(self, report: ScamReport, lang: str, budget: Budget, country: str | None = None) -> Reply:
        lang = lang if lang in SUPPORTED_LANGUAGES else "en"
        facts = [f for f in (self.fact_by_suffix(s, country) for s in report.fact_ids) if f]
        report_fact = self.fact_by_suffix("report-333", country)
        pieces = [HEADLINES[report.verdict][lang]]
        if report.signals:
            shown = report.signals if budget.max_chars >= 250 else report.signals[:1]
            pieces.append(f"{SIGNS_LABEL[lang]} {'; '.join(s.explain[lang] for s in shown)}.")
            pieces.append(REPORT_LINE[lang] if report_fact else GENERIC_REPORT_LINE[lang])
            for f in facts:
                if f.topic == "fraud" and not f.contacts:
                    pieces.append(f.render(lang, short=True)[0])
        else:
            pieces.append(NEUTRAL_ADVICE[lang])
        text = pieces[0]
        for piece in pieces[1:]:  # add what fits; skip a piece that does not, keep trying smaller ones
            if len(f"{text} {piece}") <= budget.max_chars:
                text = f"{text} {piece}"
        cited = facts + ([report_fact] if report_fact and report_fact not in facts and report.signals else [])
        return Reply(truncate_words(text, budget.max_chars), ReplyKind.SCAM, lang, _cite(cited),
                     actions=[{"type": "scam_verdict", "verdict": report.verdict.value, "score": report.score,
                               "signals": [s.id for s in report.signals]}])

    def fact_by_suffix(self, suffix: str, country: str | None = None) -> ContextFact | None:
        """A fact by its id within any pack that applies to the country. Operator specific guidance
        is never shown to a caller in another country."""
        country = (country or self.config.country or "").upper()
        matches = [f for f in self.store if f.id.endswith("/" + suffix)
                   and (not f.scope.countries or (country and country in f.scope.countries))]
        matches.sort(key=lambda f: f.id)
        return matches[0] if matches else None

    def browse(self, pack_id: str, index: int, lang: str, budget: Budget,
               country: str | None = None) -> tuple[str, bool]:
        """One fact of a pack, for menu browsing. Returns (text, has_more)."""
        pack = next((p for p in self.packs if p.id == pack_id), None)
        if pack is None:
            return "", False
        facts = [f for f in pack.facts if (country or not f.scope.countries) and self.store.allowed(f, ContextQuery(
            country=country, min_review=self.config.min_review,
            include_verified=self.config.include_verified))]
        if index >= len(facts):
            return "", False
        fact = facts[index]
        text = fact.render(lang, short=budget.short)[0]
        if fact.safety_critical:
            missing = [c.number for c in self.contacts_for_facts([fact], country) if c.number not in text]
            if missing:
                call = call_line(", ".join(dict.fromkeys(missing)), lang)
                text = f"{truncate_words(text, budget.max_chars - len(call) - 1)} {call}"
        return truncate_words(text, budget.max_chars), index + 1 < len(facts)

    def _contact_facts(self, country: str | None = None) -> list[ContextFact]:
        """Facts that publish phone lines for the country. Emergency contact facts come first. With no known country,
        only lines that serve everywhere count, so a caller from outside ACE's countries is never given another
        country's number; with none, the reply tells them to call their local emergency number."""
        facts = [f for f in self.store if f.contacts
                 and (not f.scope.countries or (country is not None and country in f.scope.countries))]
        return sorted(facts, key=lambda f: (0 if f.topic == "emergency_contacts" else 1, f.id))

    def _canonical(self, contacts: list[Contact], country: str | None = None) -> list[Contact]:
        """Deduplicate by number, using the emergency pack's version of each line when it exists."""
        canonical: dict[str, Contact] = {}
        for f in self._contact_facts(country):
            if f.topic == "emergency_contacts":
                for c in f.contacts:
                    canonical.setdefault(c.number, c)
        out: dict[str, Contact] = {}
        for c in contacts:
            out.setdefault(c.number, canonical.get(c.number, c))
        return list(out.values())

    def topic_labels(self, lang: str, country: str | None = None, limit: int = 5) -> list[str]:
        return [p.label(lang) for p in self.packs_for(country)[:limit]]

    def _clarify_with_urgent(self, lang: str, country: str | None, budget: Budget,
                             queue: str = "health_urgent") -> Reply:
        """ACE's no checked guidance reply with the country's urgent health lines, for a message about a child whose
        only matching facts were a pregnancy's danger signs or a helpline: my son hanged himself and is still
        breathing still reaches a number on USSD and voice, where no model reads it. With queue gbv, the emergency
        and police lines, for a threat that no fact answers."""
        reply = self._clarify(lang, country)
        urgent = contacts_for(queue, self._contact_facts(country), country)
        if queue == "gbv":  # a threat: the emergency and police lines, not the support helplines
            urgent = [c for c in urgent if "emergency" in c.queues or "police" in c.label.casefold()] or urgent
        urgent = urgent[:3]
        if not urgent:
            return reply
        numbers = format_numbers(urgent, lang)
        room = max(0, budget.max_chars - len(numbers) - 1)
        reply.text = f"{truncate_words(reply.text, room)} {numbers}".strip() if room else numbers
        reply.actions = [*reply.actions, {"type": "urgent_numbers", "line": numbers}]
        numbered = {c.number for c in urgent}
        reply.citations = _cite([f for f in self._contact_facts(country) if f.topic == "emergency_contacts"
                                 and any(c.number in numbered for c in f.contacts)])
        return reply

    def _clarify(self, lang: str, country: str | None = None) -> Reply:
        topics = ", ".join(self.topic_labels(lang, country)) or "help"
        text = say("clarify", lang, topics=topics)
        if not self.config.tips:  # every clarify text ends with a sentence offering TIP, after the topics
            cut = text.rfind(topics) + len(topics)
            text = text[:cut] + (text[cut] if cut < len(text) and text[cut] in ".։።۔" else ".")
        return Reply(text, ReplyKind.CLARIFY, lang)

    @staticmethod
    def _system(text: str, lang: str, end: bool = False) -> Reply:
        return Reply(text, ReplyKind.SYSTEM, lang, end_session=end)

    @staticmethod
    def covered_countries() -> list[str]:
        return list(COUNTRIES)


def _listing(items: list[str], lang: str) -> str:
    """A, B or C, with the word for or in the reply's language."""
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} {OR_WORD.get(lang, 'or')} {items[-1]}"


def coherent(scored: list[ScoredFact], keep_ratio: float = 0.75) -> list[ContextFact]:
    """Keep the answer on one topic: facts from the top fact's topic, plus any other
    fact that is nearly as relevant as the top one."""
    top = scored[0]
    best = max(s.relevance for s in scored) or 1.0
    out = []
    for s in scored:
        same = (s.fact.vertical, s.fact.topic) == (top.fact.vertical, top.fact.topic)
        if same or s.relevance >= keep_ratio * best:
            out.append(s.fact)
    return out


# The licence of the pack each fact came from, so every citation names the terms its text is shared under.
_PACK_LICENCE: dict[str, str] = {}


def _date_text(value: object) -> str | None:
    """A fact's checked date as text, or None when it has none (never the word None)."""
    if value is None or value == "":
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _cite(facts: list[ContextFact]) -> list[Citation]:
    seen: dict[str, Citation] = {}
    for f in facts:
        checked = _date_text(f.checked_on)
        seen.setdefault(f.id, Citation(f.id, f.source, f.review_status.value, f.source_url,
                                       licence=_PACK_LICENCE.get(f.id), date=checked or None))
    return list(seen.values())


def _raise(sink: HandoffSink, queue: str, key: str, text: str, channel: str, country: str | None) -> None:
    """Raise a handoff, passing the country to sinks that take it (sinks written before 2.4 do not)."""
    params = inspect.signature(sink.raise_handoff).parameters
    if "country" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        sink.raise_handoff(queue, key, text, channel, country=country)
    else:
        sink.raise_handoff(queue, key, text, channel)
