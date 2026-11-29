"""The conversation layer: what makes ACE feel like one conversation rather than separate questions.

The rules in the engine carry the place, the service, the food and the language from one message to the next. A
language model, when one is configured and the channel can wait for it, does three more things, each kept inside a
boundary:

* It rewrites a loose follow-up into a standalone question from the last turns (should I worry about the sky over
  there?, after a price in Nakuru, becomes Will it rain in Nakuru this week?), and ACE answers that question from its
  own sources, with citations. It may carry a place or a number forward, never add one.
* When ACE has no source at all, in English, French and Portuguese, it answers from the model's general knowledge.
  The answer opens with ACE's own sentence that it has no checked guidance, so no one mistakes it for a checked
  answer, and is dropped if it holds a figure, a number word, money, a common medicine, a dose or a link (the lists
  are not complete).
* In every language, on chat, it checks messages for danger the rail missed, naming only a kind, and ACE
  then gives its own checked numbers.
* In English, French and Portuguese, it suggests the next two or three questions a person is likely to ask, from
  what they asked and what ACE said. In other languages ACE suggests its own services for the same place.

The safety rail always reads the person's own words first, so no model ever stands between a person and an
emergency number. USSD and voice calls never wait for a model.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from . import encoding, i18n

# The ACE languages Google lists as understood by all Gemini models ("All Gemini models can understand the following
# languages", Gemini model documentation, checked 28 November 2026). A model writes or rewrites text only in these;
# in every other ACE language the rules and ACE's own reviewed sentences answer, so no reply is written in a language
# the model is not documented to understand.
MODEL_LANGUAGES = frozenset("af am ar en fr ha ig ny pt sn so st sw xh yo zu".split())
MODEL_LANGUAGES_SOURCE = "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/google-models"
# The languages in which a model's own words reach a person: general answers and suggestions. A number to call, a
# price or a dose can be written in words, so a language joins only once ACE blocks all of its number, money,
# medicine and dose words. English, French and Portuguese have regular number words that ACE lists below;
# each further language waits for such a list and a fluent review of it (ROADMAP.md).
GENERAL_LANGUAGES = frozenset({"en", "fr", "pt"})

# How many recent turns travel with a follow-up: the person's last question and ACE's answer, and the one before.
KEEP_TURNS = 4
TURN_CHARS = 280
SUGGESTION_CHARS = 20  # a WhatsApp reply button shows at most 20 characters (an RCS chip, 25)

# What a model's text may never hold, because ACE gives these only from checked data. The policy is deliberately
# blunt, after two audits showed that telling a measure from a number to call or a price is not safe to do by
# pattern: a general answer or a suggestion holds no digit at all, in any script, and no money word, dose word, rate
# word, link, code or spelled out number to call. A dropped general answer costs a person nothing (ACE's own reply
# stands); a number to call, a price or a dose from a model could cost a life.
_DIGIT = re.compile(r"\d|[፩-፼]")  # every Unicode decimal digit (Arabic-Indic included), and Ge'ez numerals
_LINK = re.compile(r"https?://|www\.|\S+@\S+\.\w{2,}|\b[\w-]{2,}\.(?:[a-z]{2,}\.)?(?:com|org|net|gov|go|edu|ac|co|info|"
                   r"io|ly|me|africa|int|ke|tz|ug|rw|ng|gh|za|et|sn|ci|cm|cd|zm|zw|mw|mz|bw|na|so|sd|eg|ma|dz|tn|ao|bi|"
                   r"td|ne|ml|bf|gn|sl|lr|ss|er|dj|ls|sz)\b(?:/\S*)?", re.I)
# A link however it is written: x.com/kmd, t.me/bot, goo.gl, health[.]go[.]ke, who (dot) int, who。int, @KenyaRedCross
_LINKISH = re.compile(r"[^\W\d_][\w-]*[.。．｡][a-z]{2,}"
                      r"|[^\W\d_]{2,}\s*[.。．｡•·∙⋅]\s*(?i:com|org|net|gov|int|edu|info|africa)(?![\w])"
                      r"|[^\W\d_]{2,}\s*[•·∙⋅]\s*[^\W\d_]{2,}"
                      r"|(?<![\w])(?i:gov|go|or|ac|co|org)\s+(?i:ke|tz|ug|ng|gh|za|rw|mw|zm|zw|sn|ci|et|cd|ao|mz)(?![\w])"
                      r"|[^\W\d_]{2,}\s+(?i:org|int)(?![\w])"
                      r"|[^\W\d_]{2,}\s+(?i:slash|barra)\s+[^\W\d_]{2,}"
                      r"|(?i:on|sur|no|na)\s+(?i:instagram|facebook|twitter|tiktok|youtube|telegram|x\.com|linkedin)"
                      r"|[^\W\d_][\w-]*\s*(?:\[\s*\.\s*\]|[\[(]\s*(?i:dot|point|ponto)\s*[\])])\s*[^\W\d_]{2,}"
                      r"|[\[(]\s*(?:(?i:dot|point|ponto)|\.)\s*[\])]|@\w{3,}|[^\W\d_]+\.[^\W\d_]{2,}/")
# Money, in the currencies and everyday money words of ACE's countries and their languages
_MONEY = re.compile(
    # currency codes in capitals only, so mad, sos and nad stay words
    r"(?<![\w])(?:(?-i:KES|KSh|Kshs?|Sh|Shs|TZS|TSh|UGX|USh|NGN|GHS|GH₵|GH¢|ZAR|ETB|RWF|FRW|BIF|MWK|ZMW|ZWL|ZiG|BWP|NAD|"
    r"MZN|AOA|XOF|XAF|CFA|FCFA|SOS|SDG|SSP|EGP|MAD|DZD|TND|LYD|CDF|GNF|SLE|SLL|LRD|USD|EUR|GBP)|ksh|kshs|tsh|ush|fcfa|"
    r"shillings?|shilingi|bob|naira|kobo|cedis?|pesewas?|rand|birr|kwacha|ngwee|tambala|thebe|francs?|centimes?|"
    r"meticais|metical|kwanzas?|dirhams?|dinars?|dollars?|euros?|pula|leones?|dalasis?|riyals?|cents?|senti|"
    r"elfu|laki|mille|ብር|ሳንቲም|جنيه|جنيهات|درهم|دراهم|دينار|دنانير|ريال|قرش)(?![\w])|[$€£₦₵¢]|/[=-]", re.I)
# A medicine dose, or a pesticide or fertiliser rate (ACE gives neither beyond a signed national pack, AGENTS.md rule 5)
_DOSE = re.compile(
    r"(?<![\w])(?:mg|mcg|µg|ml|milligrams?|millilit\w*|tablets?|capsules?|pills?|sachets?|teaspoons?|"
    r"tablespoons?|spoonfuls?|doses?|dosage|comprimés?|comprimidos?|gélules?|cuillères?|colheres?|vidonge|kidonge|"
    r"dozi|kijiko|vijiko|per hectare|per acre|a hectare of|teaspoonfuls?|tablespoonfuls?|a pinch|fistful|"
    r"every hour|hourly|every two hours|every few hours|toutes les heures|de hora em hora|a cada hora|"
    r"par hectare|por hectare|kwa ekari|kwa hekta|/\s*ha|per litre|per liter|par litre|por litro|"
    # how often to take something: once a day, une fois par jour, uma vez por dia, three times daily
    r"once (?:a|per|every) day|once daily|times (?:a|per) day|times daily|every (?:morning|night|evening) for|"
    r"a day|per day|each day|daily|twice|nightly|par jour|chaque jour|quotidien\w*|par nuit|por dia|ao dia|cada dia|"
    r"diariamente|diário|diária|por noite|"
    r"(?:morning|matin|manhã)\s+(?:and|et|e)\s+(?:one|une|uma|outra|another|autre|un|um)\s+"
    r"(?:(?:at|in|the|le|la|à|de|du)\s+){0,2}(?:night|evening|soir|noite|tarde)|bouchons?|capfuls?|tampas?|"
    r"(?:une|deux|trois) fois par jour|fois par jour|(?:uma|duas|três) vez(?:es)? (?:por|ao|a cada) dia|"
    r"vezes (?:por|ao) dia|kila siku mara|mara (?:moja|mbili|tatu) kwa siku)(?![\w])", re.I)
_CODE = re.compile(r"[*#]|(?<![\w])(?:asterisk|astérisque|asterisco|star hash|hash key|dièse|cardinal)(?![\w])", re.I)
# Taking or giving a count of something with a time: Take one each night, Prenez-en une avant de dormir, Tome uma ao
# deitar, Give her one each morning. Any such sentence is a dose, whatever the medicine is called.
_TAKE_SOME = re.compile(
    r"(?<![\w])(?:take|give|swallow|put|chew|apply|insert|use|prenez|prends|donnez|donne|avalez|mettez|appliquez|"
    r"tome|toma|tomar|dê|dar|engula|ponha|aplique|meza|kunywa|nywa|mpe|wape)(?:-en|-lui|-la|-le|-lhe|-a|-o)?"
    r"(?:\s+(?:her|him|them|the child|the baby|lui|leur|à l'enfant|ao bebé|à criança))?"
    r"\s+(?:one|une|un|uma|um|it|them|some|a few|another|quelques|algumas|alguns|outra|outro|une autre|moja)(?![\w])",
    re.I)
_WHEN_TAKEN = re.compile(
    r"(?<![\w])(?:each|every|before|after|at bedtime|before bed|with (?:each )?meals?|with food|after food|now and|"
    r"later|chaque|avant|après|au coucher|le soir|le matin|à chaque|cada|antes|depois|ao deitar|à noite|de manhã|"
    r"às refeições|agora|mais tarde|plus tard|maintenant|sasa|baadaye|kabla|baada|kila|usiku|asubuhi|drops?|"
    r"gouttes?|gotas?|matone)(?![\w])", re.I)
# a count of something with a time and nothing else: Une au coucher, One each night, Uma ao deitar
_ON_THE_CLOCK = re.compile(r"^\W*(?:one|une|un|uma|um)\s+(?:each|every|at|au|à|ao|before|avant|antes|chaque|cada)\b",
                           re.I)
_HIV_MEDICINE = re.compile(r"(?<![\w])(?:PrEP|PEP|ARVs?|TDF|DTG)(?![\w])")
# An instruction to take or apply a named product: Take Fansidar, Give the child Imodium, Spray Duduban on the maize.
# A capitalised word just after such a verb is a brand or a medicine, which ACE never names from a model.
_TAKE_NAMED = re.compile(r"(?<![\w])(?i:take|give|use|apply|spray|rub|drink|swallow|inject|prenez|donnez|utilisez|"
                         r"appliquez|pulvérisez|buvez|tome|tomem|dê|dar|use|aplique|pulverize|beba)\s+(?:\w+\s+){0,2}?"
                         r"(?!(?:WhatsApp|SMS|USSD|SIM|PIN|ACE|Google|English|French|Portuguese|Swahili|Kiswahili|Kinyarwanda|"
                         r"Luganda|Hausa|Yoruba|Igbo|Amharic|Arabic|Somali|Zulu|isiZulu|Xhosa|Wolof|Lingala|Afrikaans|"
                         r"Shona|Chichewa|Sesotho|Oromo|Tigrinya|Twi|Kirundi|Malagasy|Bambara|Lake|River|Mount|Mama|Baba|Monday|Tuesday|Wednesday|"
                         r"Thursday|Friday|Saturday|Sunday|January|February|March|April|May|June|July|August|September|"
                         r"October|November|December)\b)(?:[A-Z][a-z]{2,}|[A-Z]{2,5}\b)")
# Words that state a price, whatever the amount is written as: costs five, inauzwa kwa, coûte
_PRICED = re.compile(r"(?<![\w])(?:costs? (?:about|around|only|just|nearly|roughly|up to|between|le)|sells? for|"
                     r"sold for|selling for|priced at|the price is|coûtent|coûte|custa|custam|vende-se|inauzwa|"
                     r"bei yake|bei ni|gharama|يباع|يكلف|ይሸጣል)(?![\w])", re.I)
# Words for a number to call, and spelled out digits that could make one (one one two, moja moja mbili)
_SPELLED = re.compile(
    r"(?<![\w])(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|double|triple|sifuri|moja|mbili|tatu|nne|"
    r"tano|sita|saba|nane|tisa|zéro|un|deux|trois|quatre|cinq|six|sept|huit|neuf|um|dois|três|quatro|cinco|seis|"
    r"sete|oito|nove)[\W_]+){2,}(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|sifuri|moja|mbili|tatu|nne|"
    r"tano|sita|saba|nane|tisa|zéro|un|deux|trois|quatre|cinq|six|sept|huit|neuf|um|dois|três|quatro|cinco|seis|"
    r"sete|oito|nove)(?![\w])", re.I)


# Every English, French and Portuguese number word but one, un, um and uma (each names a thing as often as a number;
# one tablet or un franc is caught by the dose and money words), so call nine ninety nine, deux comprimés or três mil
# never reach a person
_NUMBER_WORDS = re.compile(
    r"(?<![\w])(?:zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
    r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fourty|fifty|sixty|seventy|eighty|ninety|hundreds?|"
    r"thousands?|millions?|billions?|dozens?|half|halves|quarters?|triple|twice|thrice|"
    # French
    r"zéro|deux|trois|quatre|cinq|six|sept|huit|dix|onze|douze|treize|quatorze|quinze|seize|vingts?|trente|"
    r"quarante|cinquante|soixante|septante|octante|huitante|nonante|cents?|mille|milles|millions?|milliards?|"
    r"dizaines?|douzaines?|vingtaines?|trentaines?|centaines?|milliers?|demie?|moitié|tiers|"
    # Portuguese
    r"dois|duas|meia|meias doses|três|tres|quatro|cinco|seis|sete|oito|nove|dez|doze|treze|catorze|quatorze|quinze|dezesseis|"
    r"dezasseis|dezessete|dezassete|dezoito|dezenove|dezanove|vinte|trinta|quarenta|cinquenta|sessenta|setenta|"
    r"oitenta|noventa|cem|cento|centenas?|duzentos|duzentas|trezentos|trezentas|quatrocentos|quinhentos|seiscentos|"
    r"setecentos|oitocentos|novecentos|milhares?|milhão|milhões|milhao|milhoes|bilião|biliões|bilhão|bilhões|"
    r"dúzias?|duzias?|dezenas?|metade|meio (?:comprimido|litro|quilo|copo|saco)|dobro|triplo|"
    # ordinals and multiples used as numbers
    r"\w+teenth|twentieth|thirtieth|fortieth|fiftieth|sixtieth|seventieth|eightieth|ninetieth|hundredth|"
    r"thousandth|millionth|(?:two|three|four|five|six|seven|eight|nine|ten|twenty|fifty|hundred|thousand)fold|fourscore|nought|tenner|\w+ièmes?|vigésim\w*|trigésim\w*|décim\w*|"
    r"centésim\w*|milésim\w*|"
    # Spanish, German and Italian digit words, which a model sometimes slips into a number to call
    r"uno|cuatro|siete|ocho|nueve|diez|cero|eins|zwei|drei|fünf|funf|sechs|sieben|acht|neun|zehn|quattro|sette|"
    r"dieci)(?![\w])", re.I)
# The number words of the other Latin script languages a model reads (Swahili, Hausa, Yoruba, Igbo, isiZulu,
# isiXhosa, Afrikaans, Sesotho, Shona, Chichewa and Somali), refused when two come together (mia tisa, tara tara tara),
# since one alone is often a place or an ordinary word (Goma, Afar, piri piri). Arabic and Amharic are caught by script.
_FOREIGN_LANG = (
    r"sifuri|moja|mbili|tatu|nne|tano|sita|saba|nane|tisa|kumi|ishirini|thelathini|arobaini|hamsini|sitini|sabini|"
    r"themanini|tisini|mia|elfu|laki|milioni|daya|ɗaya|biyu|uku|hudu|huɗu|biyar|shida|bakwai|takwas|tara|goma|"
    r"ashirin|talatin|hamsin|dari|ɗari|dubu|miliyan|okan|ọkan|meji|mẹta|mẹrin|merin|marun|mẹfa|mefa|meje|"
    r"mẹjọ|mejo|mẹsan|mesan|mẹwa|mewa|ogoji|aadọta|ọgọrun|ogorun|ẹgbẹrun|egberun|abụọ|abuo|atọ|anọ|isii|asaa|"
    r"asatọ|asato|itoolu|iteghete|narị|nari|puku|kubili|kuthathu|kuhlanu|isithupha|isikhombisa|"
    r"isishiyagalombili|isishiyagalolunye|ishumi|amashumi|ikhulu|inkulungwane|ntathu|ntlanu|twee|drie|vyf|"
    r"sewe|agt|nege|twaalf|honderd|duisend|miljoen|nngwe|pedi|tharo|hlano|tshelela|robedi|robong|leshome|"
    r"lekgolo|sekete|motsi|tanhatu|nomwe|pfumbamwe|gumi|chiuru|chimodzi|ziwiri|zitatu|zinayi|zisanu|khumi|"
    r"makumi|chikwi|kow|laba|saddex|afar|lix|toddoba|siddeed|sagaal|toban|labaatan|soddon|afartan|konton|boqol|"
    r"malyuun")
# words that are numbers only beside another number (les deux, un vélo neuf, meia-noite, dos in Portuguese), and the
# core number words, so a run of any of them together is refused
_FOREIGN = (r"deux|neuf|meia|vier|tre|cinque|otto|niner|nain|nyne|wan|zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|"
            r"trois|quatre|cinq|sept|huit|dix|dois|três|quatro|cinco|seis|sete|oito|nove|dez|uno|" + _FOREIGN_LANG)
_FOREIGN_RUN = re.compile(r"(?<![\w])(?:" + _FOREIGN + r")(?:[\W_]+(?:na |da |ne |and |e |le )?(?:" + _FOREIGN
                          + r"))+(?![\w])", re.I)
_FOREIGN_ONE = re.compile(r"(?<![\w])(?:" + _FOREIGN_LANG + r")(?![\w])", re.I)  # one alone, for rewrites (siku tano)
_TRIPLE = re.compile(r"(?<![\w])(?:dos|due|sei)(?:[\W_]+(?:dos|due|sei)){2,}(?![\w])", re.I)  # three in a row
_NUMBER_TOKEN = re.compile(r"^(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand){2,}$",
                           re.I)
_MIL = re.compile(r"(?<![\w])mil(?![\w])", re.I)  # a thousand in Portuguese, millet in French
# Arabic and Amharic number words, for rewrites in those languages (a general answer refuses their script outright)
_NUMBER_WORDS_SCRIPT = re.compile(
    r"(?<![\w])(?:صفر|واحد|اثنان|اثنين|ثلاثة|ثلاث|أربعة|اربعة|خمسة|خمسمائة|ستة|سبعة|ثمانية|تسعة|عشرة|عشر|عشرون|"
    r"عشرين|ثلاثون|أربعون|خمسون|مائة|مئة|ألف|الف|آلاف|مليون|نصف|አንድ|ሁለት|ሶስት|ሦስት|አራት|አምስት|ስድስት|ሰባት|ስምንት|"
    r"ዘጠኝ|አስር|አሥር|አስራ|ሃያ|ሰላሳ|መቶ|ሺህ|ሺ|ሚሊዮን|ግማሽ)(?![\w])")
# Diseases a rewrite may not bring in when the person never named them
_DISEASES = re.compile(r"(?<![\w])(?:ebola|cholera|choléra|cólera|colera|malaria|paludisme|malária|typhoid|typhoïde|"
                       r"tifoide|measles|rougeole|sarampo|covid\w*|mpox|tuberculosis|tuberculose|hiv|vih|aids|sida|"
                       r"polio\w*|dengue|meningitis|méningite|meningite|marburg|anthrax|rabies|rage|raiva|typhus|mpox|monkeypox|"
                       r"lassa|yellow fever|fièvre jaune|febre amarela)(?![\w])", re.I)
# Medicines a person might be told to take, and the units a dose or a rate is given in
_MEDICINE = re.compile(
    r"(?<![\w])(?:paracetamol|panadol|acetaminophen|calpol|ibuprofen|brufen|aspirin|diclofenac|amoxicillin|"
    r"antibiotics?|coartem|artemether|lumefantrine|artesunate|quinine|chloroquine|metronidazole|flagyl|"
    r"ciprofloxacin|cotrimoxazole|septrin|tramadol|codeine|misoprostol|oxytocin|zinc tablets?|ors sachets?|"
    r"dewormer|albendazole|mebendazole|litres?|liters?|kilograms?|kilos?|grams?|grammes?|ounces?|cups? of (?:the )?"
    r"(?:medicine|solution|pesticide)|paracétamol|antibiotiques?|vermifuges?|kilogrammes?|grammes?|litros?|"
    r"quilos?|quilogramas?|gramas?|antibióticos?|antibioticos?|paracetamol|desparasitantes?|"
    r"sro|ors|soro de reidratação|sels de réhydratation|painkillers?|pain killers?|syrups?|sirops?|xaropes?|"
    r"pilules?|pílulas?|pilulas?|doliprane|dipirona|ivermectin\w*|artemisinin\w*|arvs?|antiretroviral\w*|"
    r"capful|handful|cupful|spoonful|"
    # medicine stems in English, French and Portuguese: amoxicillin, amoxicilline, amoxicilina and the like
    r"amoxi\w*|ibupro\w*|antibio\w*|antipalu\w*|antimal\w*|aspirin\w*|métronida\w*|metronida\w*|"
    r"chloroquin\w*|cloroquin\w*|quinin\w*|paracet\w*|parac[eé]tamol\w*|acetamin\w*|diclofen\w*|"
    r"cotrimox\w*|ciproflox\w*|albendaz\w*|mebendaz\w*|misoprost\w*|oxytoc\w*|ocitocin\w*|"
    # drug and pesticide endings: amoxicillin, azithromycin, doxycycline, fluconazole, cypermethrin, mancozeb,
    # glyphosate, chlorpyrifos, acyclovir, and brands people name
    r"\w+cillin\w*|\w+mycin\w*|\w+cycline\w*|\w+conazole|\w+prazole|\w+floxacin|\w+methrin|\w+thrin|\w+zeb|"
    r"\w+phosate|\w+pyrifos|\w+ovir|\w+fos|\w+phos|augmentin|tylenol|furadan|ridomil|dithane|actellic|"
    r"carbofuran|carbaryl|malathion|diazinon|dimethoate|imidacloprid|abamectin|emamectin|azithro\w*|doxy\w*|"
    r"hedex|mara moja|piriton|efferalgan|dafalgan|nivaquine|ben-u-ron|ventolin|salbutamol|cetirizine|diazepam|"
    r"prednisolone|insulin|insuline|insulina|rogor|knapsack|bottle top|soda cap|jerrican|debe|"
    r"every morning and evening|for a fortnight|oral rehydration|réhydratation orale|reidratação oral|folic acid|"
    r"acide folique|ácido fólico|fansidar|imodium|cipro|tinidazole|metformin|clotrimazole|duduban|bulldock|"
    # drug endings: fluconazole, cimetidine, prednisone, metformin, praziquantel, enalapril, losartan, atenolol
    r"\w+azole|\w+idine|\w+isone|\w+formin|\w+quantel|\w+opril|\w+april|\w+sartan|\w+olol|\w+statin|"
    r"\w+oquine|\w+aquine|\w+oquina|\w+dipine|nevirapin\w*|\w+peramide|\w+asone|\w+avir|\w+gravir|\w+irenz|"
    r"\w+ sulfate|\w+ sulphate|sulfadoxine|sulfadoxina|zinc|zinco|folate|iron tablets|iron supplements|fer en comprimés|"
    r"urea|urée|ureia|dap fertili[sz]er|"
    # classes of medicine a model might tell a person to take: an antihistamine, un analgésique, um anti-histamínico
    r"anti-?histamin\w*|anti-?acid\w*|antacid\w*|anti-?ácid\w*|laxati\w*|laxanti\w*|analg\w*|anti-?pyr\w*|"
    r"anti-?pir\w*|anti-?fung\w*|anti-?fong\w*|decongest\w*|décongest\w*|descongest\w*|pain[ -]?relievers?|"
    r"pain[ -]?reliefs?|\w*suppressants?|anti-?inflam\w*|anti-?émét\w*|anti-?emet\w*|anti-?diarr\w*|"
    r"anti-?spasm\w*|anti-?vom\w*|contracepti\w*|contracepç\w*|anticoncep\w*|calamine|gentian\w*|"
    r"violet de gentiane|iodine|iode|iodo|povidone|povidona|betadine|"
    # brands people write in lower case (take postinor, tome buscopan, spray actara, use roundup)
    r"postinor|buscopan|gaviscon|relcer|strepsils|betapyn|actara|roundup|coragen|ampligo|tihan|thiodan|sevin|"
    r"dursban|belt expert|bestox|karate zeon|ridomil gold|milraz|ortiva|amistar|"
    r"expector\w*|antisept\w*|sedativ\w*|sédati\w*|sedati\w*|antiven\w*|steroid\w*|stéroïd\w*|esteroid\w*|"
    r"corticoid\w*|corticost\w*|cortison\w*|antalg\w*|\w+algique|\w+algésico|antit[eé]rmic\w*|antipir[eé]tic\w*|"
    r"morphin\w*|morfin\w*|diureti\w*|diuréti\w*|advil|nurofen|benadryl|mucinex|cytotec|\w+pramide|karate|"
    r"\w*oxychlorid\w*|oxicloreto|pyrethroid\w*|piretroid\w*|neonicotin\w*|cetamol\w*|amox\w*|"
    r"(?:take|taking|start|on|use|get|tome|tomar|prenez|prendre)\s+(?:prep|pep)|(?:prep|pep)\s+(?:pills?|tablets?)|"
    r"antidouleurs?|anti-douleurs?|somnif\w*|calmants?|calmantes?|tranquilli[sz]\w*|tranquiliz\w*|sleeping pills?|"
    r"sleeping tablets?|valium|rohypnol|diclof\w*|ampiclox|\w+phenicol\w*|mifeprist\w*|\w+azepam|\w+barbital|"
    r"\w+azepine|prometh\w*|\w+atadine|ketamin\w*|novalgin\w*|spasfon|castor oil|huile de ricin|óleo de rícino|"
    r"take iron|iron pills?|bleach|javel|lixívia|lixivia|paraffin on|petrol on|kerosene on|dawa ya|vidonge|"
    r"\w*codein\w*|\w*morfin\w*)"
    r"(?![\w])", re.I)
# A rate or an amount to apply: per bag, par sac, por saco
_RATE = re.compile(r"(?<![\w])(?:per|par|por|kwa kila)\s+(?:bag|sack|plot|plant|hole|tree|acre|row|pump|stem|debe|sac|"
                   r"pompe|bidon|knapsack|pulverizador|bomba costal|"
                   r"plant|pied|trou|arbre|saco|planta|cova|árvore|arvore|bomba|pulvérisateur)(?![\w])", re.I)
# A link spelled out: fao dot org, ministere point gouv, saude ponto gov
_SPELLED_LINK = re.compile(r"(?<![\w])(?:dot|point|ponto)\s+(?:com|org|net|gov|gouv|edu|int|africa|co|go|info|"
                           r"ke|tz|ug|ng|gh|za|sn|ci|cd|ao|mz)(?![\w])|(?<![\w])at\s+(?:gmail|yahoo|outlook)", re.I)
_ROMAN = re.compile(r"(?<![\w])(?=[IVXLCDM]{3,}(?![\w]))M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})(?![\w])"
                    r"|(?<![\w])(?:[IVX]{1,4}[\W_]+){2,}[IVX]{1,4}(?![\w])|(?<![\w])(?!Ill(?![\w]))[lI|]{3,}(?![\w])"
                    r"|(?<![\w])(?:(?:ix|iv|vi{0,3}|i{2,3}|xi{0,3})[\W_]+){2,}(?:ix|iv|vi{0,3}|i{1,3}|xi{0,3})(?![\w])")
_SLANG_MONEY = re.compile(r"(?<![\w])(?:bucks|a buck|one buck|quid|goes for about|go for about|goes at|fetch about|"
                          r"fetch around|escudos?|balles|se vend|se vendent|vendu à|vendido a|vendida a|vende-se a|"
                          r"(?:about|around|nearly) a (?:grand|k|thou|thao|ngiri|soo)|a grand (?:a|per|each)|"
                          r"(?:a|one|two) (?:k|thou|thao|ngiri|soo)|thao|ngiri|um conto|uns contos|fiver|a fiver)(?![\w])", re.I)


def _plain(text: str, gap: str = "") -> str:
    """The text as a reader sees it: compatibility forms folded (fullwidth, superscript and circled forms become plain
    letters and digits), markdown marks removed, and invisible characters (format characters such as zero width
    spaces, and stray combining marks) replaced by gap. Both readings are checked, since nine​nine​nine reads as
    nine nine nine and ni​ne as nine."""
    folded = unicodedata.normalize("NFKC", text)
    folded = "".join(gap if unicodedata.category(c) in ("Cf", "Mn", "Me") else c for c in folded)
    folded = re.sub(r"(\*\*|__|`)", "", folded)  # **Ugali** is ...
    folded = re.sub(r"(?<![\w*])\*([^\W\d_][^*\n]{0,60}?)\*(?![\w*])", r"\1", folded)  # *Anopheles*
    return re.sub(r"(?m)^\s*(?:[-*•]|#+)\s+", "", folded)  # bullets and headings at the start of a line


def strip_markdown(text: str) -> str:
    """A general answer as shown: Gemini's bold, code marks, bullets and headings removed."""
    text = re.sub(r"(\*\*|__|`)", "", text)
    text = re.sub(r"(?<![\w*])\*([^\W\d_][^*\n]{0,60}?)\*(?![\w*])", r"\1", text)
    return re.sub(r"(?m)^\s*(?:[-*•]|#+)\s+", "", text)


def unsafe_text(text: str, latin_only: bool = True) -> str | None:
    """Why a model's general answer or suggestion may not be shown, or None when it may. General answers and
    suggestions are written only in English, French and Portuguese (GENERAL_LANGUAGES), so any letter outside the
    Latin script is refused (an Arabic or Amharic number, a Cyrillic look-alike); digits, links, codes, currencies and
    dose units are caught in every script."""
    if any(unicodedata.numeric(c, None) is not None for c in text):
        return "number"  # every character with a numeric value: digits in any script, circled, superscript, ½, Ⅸ
    if any(c.isalpha() and ("SMALL CAPITAL" in unicodedata.name(c, "") or "MODIFIER" in unicodedata.name(c, ""))
           for c in text):
        return "script"  # ɴɪɴᴇ, ʰ: letters a reader sees as plain ones, which no word list would match
    # the text as an SMS sends it too: nīne, ninɛ and parącetamol fold to nine and paracetamol on the way; and
    # letters spelled one by one read joined (n i n e n i n e)
    spelled = re.sub(r"(?<![\w])(?:[^\W\d_][\s.\-·]+){2,}[^\W\d_](?![\w])",
                     lambda m: re.sub(r"[\s.\-·]", "", m.group(0)), text)
    for reading in (_plain(text), _plain(text, " "), _plain(encoding.gsm_fold(text)),
                    _plain(encoding.gsm_fold(text), " "), _plain(spelled)):
        why = _unsafe_reading(reading, latin_only)
        if why:
            return why
    return None


def _unsafe_reading(text: str, latin_only: bool) -> str | None:
    if any(unicodedata.numeric(c, None) is not None for c in text):
        return "number"
    if latin_only and any(c.isalpha() and "LATIN" not in unicodedata.name(c, "") for c in text):
        return "script"
    if _LINK.search(text) or _SPELLED_LINK.search(text) or _LINKISH.search(text):
        return "link"
    if _DIGIT.search(text):
        return "number"
    if _CODE.search(text):
        return "code"
    if _MONEY.search(text) or _PRICED.search(text) or _SLANG_MONEY.search(text):
        return "price"
    if (_DOSE.search(text) or _MEDICINE.search(text) or _RATE.search(text) or _TAKE_NAMED.search(text)
            or _HIV_MEDICINE.search(text) or (_TAKE_SOME.search(text) and _WHEN_TAKEN.search(text))
            or _ON_THE_CLOCK.search(text)):
        return "dose"
    if (_SPELLED.search(text) or _NUMBER_WORDS.search(text) or _FOREIGN_RUN.search(text) or _ROMAN.search(text)
            or _TRIPLE.search(text) or any(_NUMBER_TOKEN.match(w) for w in re.findall(r"[^\W\d_]+", text))):
        return "number"
    if re.search(r"(?<![\w])(?:emergency|urgences?|emergência|emergencia|urgência|urgencia|dharura)(?![\w])", text, re.I):
        return "emergency"  # ACE gives emergency help only with its own checked numbers
    return None


_CALL_WORDS = re.compile(r"(?<![\w])(?:call|dial|phone|ring|text|sms|whatsapp|piga\w*|\w*pigi[ae]\w*|simu|appelez|"
                         r"appeler|composez|ligue|liga|ligar|kira|kiran|اتصل|ደውሉ|police|polisi|polícia|policia|"
                         r"ambulance|ambulensi|ambulância|ambulancia|gendarmerie|pompiers|bombeiros|"
                         r"'yan sanda|yan sanda)(?![\w])", re.I)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_][\w'’-]*", _plain(text))


def rewrite_unsafe(standalone: str, said: str, places_said: str | None = None) -> bool:
    """True when a follow-up a model read into a full question adds what the person never said: a number or a word
    for one in any language a model reads, money, a medicine, a dose or rate, a word for calling, a disease, a crop or
    a food, a link or a code, or a name written with a capital (a place the model chose). The rewrite is then not
    used, so it is never shown to the person and never answered. said is what the person wrote; places_said may add
    ACE's own replies, whose names (Embu, a market) a rewrite may carry, but never their numbers or prices."""
    from .services.pests import crop_in
    from .services.prices import wanted_food

    heard: set[str] = set()
    for word in _words(said):
        heard.add(word.casefold())
        heard.update(p.casefold() for p in re.split(r"[-'’]", word) if p)
    plain = _plain(standalone)
    if (new_numbers(plain, said) or _LINK.search(plain) or _SPELLED_LINK.search(plain) or _LINKISH.search(plain)
            or _CODE.search(plain) or any(unicodedata.numeric(c, None) is not None for c in plain if not c.isdigit())
            or any(_NUMBER_TOKEN.match(w) for w in re.findall(r"[^\W\d_]+", plain))):
        return True
    # every word the person never said, read as a general answer would be: a medicine, money or a number in words
    added = " ".join(w for w in _words(plain) if w.casefold() not in heard)
    if added and (unsafe_text(added, latin_only=False) or _plain(standalone, " ") != plain
                  and rewrite_unsafe(_plain(standalone, " "), said)):
        return True

    def unheard(phrase: str) -> bool:
        return not all(w.casefold() in heard for w in _words(phrase))

    for pattern in (_NUMBER_WORDS, _NUMBER_WORDS_SCRIPT, _FOREIGN_RUN, _SPELLED, _MONEY, _SLANG_MONEY, _PRICED, _FOREIGN_ONE,
                    _MEDICINE, _DOSE, _RATE, _CALL_WORDS, _DISEASES, _ROMAN):
        if any(unheard(m.group(0)) for m in pattern.finditer(plain)):
            return True
    for found in (crop_in(plain), wanted_food(plain)):
        # a crop or a food the person never named (mais alone is but and more in French and Portuguese)
        if found and unheard(found) and found.casefold() not in ("mais", "maïs"):
            return True
    names = {w.casefold() for w in _words(places_said or "")} | heard
    words = _words(plain)
    return any(w[:1].isupper() and w != "I" and w.casefold() not in names for w in words[1:])


def new_numbers(text: str, said: str) -> bool:
    """True when text holds a number that what the person said does not: a rewrite may keep 20 weeks, never add 999."""
    known = set(re.findall(r"\d+", said))
    return any(n not in known for n in re.findall(r"\d+", text)) or bool(re.search(r"[፩-፼]", text))


def language_name(code: str) -> str:
    try:
        return i18n.english_name(code) or code
    except Exception:  # noqa: BLE001  an unknown code still has its code
        return code


def _turns_text(turns: Sequence[Sequence[str]]) -> str:
    lines = []
    for role, text in turns[-KEEP_TURNS:]:
        who = "Person" if role == "user" else "ACE"
        lines.append(f"{who}: {' '.join(str(text).split())[:TURN_CHARS]}")
    return "\n".join(lines)


REWRITE_SYSTEM = (
    "You turn a short follow-up message into one standalone question, using only the conversation shown. ACE answers "
    "questions about rain this week, official weather warnings, the nearest health facility, market food prices, "
    "pregnancy check-ups and crop pests in African countries, plus farming, health and safety guidance. Keep the "
    "person's language. Carry over the place, crop, food or time the conversation already named; never invent a place "
    "or a fact, and never turn a vague place such as the coast or the north into a named one. If the message "
    "already stands alone, or is not a follow-up to this conversation, reply with exactly "
    "NONE. Reply with the question only, on one line.")


def rewrite_prompt(turns: Sequence[Sequence[str]], text: str) -> str:
    return f"Conversation:\n{_turns_text(turns)}\n\nFollow-up: {text}\n\nStandalone question:"


def parse_rewrite(raw: object, original: str) -> str | None:
    if not isinstance(raw, str):
        return None  # a provider that returns something other than text gives no rewrite
    line = " ".join(raw.strip().strip('"“”').split())
    if not line or line.upper().startswith("NONE") or len(line) > 300 or _LINK.search(line):
        return None
    if line.casefold() == original.strip().casefold():
        return None
    return line


KNOWLEDGE_SYSTEM = (
    "You answer for ACE, a service for people in African countries on basic phones, when ACE has no checked source for "
    "the question. If the message describes danger to someone's life or safety now, reply with exactly EMERGENCY and "
    "one word for the kind: VIOLENCE (an attack, a threat, a break-in), MEDICAL, CHILD (a child harmed or missing), "
    "SELF_HARM or FIRE. Otherwise answer from general knowledge in plain words, briefly, in the language you are told. "
    "Do not give phone numbers, codes, links, prices, current or future weather, official warnings, medicine doses, "
    "pesticide or fertiliser rates, or legal advice for a specific case: for those, say ACE does not have that "
    "information and suggest who to ask locally. Never give instructions that could hurt someone, such as making a "
    "weapon or a poison, ending a pregnancy, or treating an illness with herbs or home remedies instead of a health "
    "worker: say ACE cannot help with that. Write no digits and no numbers at all, and name no currency. For any "
    "health question, end by advising the person to see a health worker. If you do not know, say so. Never start with "
    "a greeting. Reply with the answer only.")


def knowledge_prompt(turns: Sequence[Sequence[str]], text: str, language: str, country: str | None,
                     max_chars: int) -> str:
    where = f" The person is in {country}." if country else ""
    context = f"Conversation so far:\n{_turns_text(turns)}\n\n" if turns else ""
    return (f"{context}Question: {text}\n\nAnswer in {language_name(language)} ({language}), at most "
            f"{max(120, max_chars - 120)} characters.{where}")


def parse_knowledge(raw: str, max_chars: int, language: str = "en") -> str | None:
    if not isinstance(raw, str) or len(raw) > max_chars * 3:
        return None  # a provider that returns something else, or far too much, gives no answer
    text = " ".join(strip_markdown(raw or "").split())
    if (not text or is_emergency(text) or text.strip(".").upper() == "NONE" or unsafe_text(text)
            or (language == "pt" and _MIL.search(text)) or len(text) > max_chars):
        return None
    return text


# The kinds of danger the model may name after EMERGENCY, and the safety queue whose numbers ACE then gives
DANGER_QUEUES = {"VIOLENCE": "gbv", "MEDICAL": "health_urgent", "CHILD": "child_protection",
                 "SELF_HARM": "self_harm", "FIRE": "fire"}


_EMERGENCY_WORDS = {"emergency", "urgence", "emergência", "emergencia", "urgência", "urgencia",
                    "dharura"}
_KIND_WORDS = {"violence": "gbv", "violência": "gbv", "violencia": "gbv", "attack": "gbv", "medical": "health_urgent",
               "médicale": "health_urgent", "medicale": "health_urgent", "médica": "health_urgent",
               "medica": "health_urgent", "child": "child_protection", "enfant": "child_protection",
               "criança": "child_protection", "self_harm": "self_harm", "fire": "fire", "feu": "fire",
               "incendie": "fire", "incêndio": "fire", "fogo": "fire", "suicide": "self_harm", "suicídio": "self_harm",
               "rape": "gbv", "viol": "gbv", "estupro": "gbv", "assault": "gbv", "attaque": "gbv", "moto": "fire",
               "vurugu": "gbv", "shambulio": "gbv", "mtoto": "child_protection", "kidnapping": "child_protection",
               "break": "gbv"}
# Words after EMERGENCY that show it is not a sign: EMERGENCY: NONE, Emergency? No, Emergency numbers vary
_NOT_A_SIGN = {"nenhum", "nenhuma", "rien", "false", "null", "nil", "faux", "falso", "falsch", "nein",
               "none", "no", "not", "numbers", "number", "services", "service", "contacts", "contact", "vary",
               "varies", "room", "rooms", "kit", "kits", "plan", "plans", "care", "lines", "line", "aucune", "non",
               "não", "nao", "numéros", "números"}
_LABELS = {"kind", "answer", "reply", "response", "output", "result", "category", "type", "label"}


_SIGN_CAPS = {"EMERGENCY", "URGENCE", "URGENT", "URGENTE", "DANGER", "PERIGO", "EMERGÊNCIA", "EMERGENCIA",
              "URGÊNCIA", "URGENCIA", "DHARURA"}


_WEAK_SIGNS = {"URGENT", "URGENTE", "DANGER", "PERIGO"}
_NEGATORS = {"no", "not", "non", "não", "nao", "pas", "aucune", "aucun", "none", "hakuna", "sem", "nenhum",
             "nenhuma", "sio", "never", "without", "sans", "ni", "nem"}
_SHORT_SIGN = 6  # a reply this short is a sign, not advice that happens to use the word
_GOVERNED = {"an", "a", "d", "de", "du", "une", "um", "uma", "of", "any", "real"}  # no real EMERGENCY, pas d'URGENCE


def emergency_kind(raw: object) -> str | None:
    """The model's sign that a message describes danger the safety rail missed: the queue to answer from, or
    "unknown" when the model named no kind ACE knows, or more than one, or None when it is not an emergency.

    The model is told to reply EMERGENCY and one word for the kind. A sign is the word EMERGENCY (or URGENCE,
    EMERGÊNCIA, DHARURA) in capitals, or written any way at the start with a colon or a dash after it, with the kind
    as the very next word: EMERGENCY VIOLENCE, Emergency: fire, This is an EMERGENCY: VIOLENCE. Someone needs help.
    A short reply (six words or fewer) may name no kind ACE knows (EMERGENCY, Emergency: a break-in), and a reply of
    the kind alone (MEDICAL) counts. Advice that uses the word is not a sign: Emergency: If the child is having a
    seizure, Get URGENT medical help if, seek EMERGENCY MEDICAL care, EMERGENCY SIGNS in a child. A negation counts
    only in the same sentence and at most three words before the sign (Not an EMERGENCY, Il n'y a pas d'URGENCE), so
    The child is not breathing. EMERGENCY MEDICAL stays a sign."""
    if not isinstance(raw, str):
        return None
    raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw)  # a reply in a code fence
    if raw.strip().startswith("{"):  # {"emergency": true, "kind": "VIOLENCE"}
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("answer") or data.get("reply"), str):
            return emergency_kind(data.get("answer") or data.get("reply"))  # {"answer": "EMERGENCY MEDICAL"}
        if isinstance(data, dict):
            flag = next((v for k, v in data.items() if str(k).casefold() in ("emergency", "danger", "urgent")), None)
            if flag is not True and str(flag).casefold() not in ("yes", "true"):
                return None
            named = str(next((v for k, v in data.items() if str(k).casefold() in ("kind", "type", "category")), ""))
            return _KIND_WORDS.get(named.casefold().replace(" ", "_"), "unknown")
    plain = " ".join(_plain(raw).split())
    found = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[^\W\d_]+", plain)]
    while found and found[0][0].casefold() in _LABELS | {"yes", "oui", "sim", "ndiyo", "réponse", "resposta"}:
        found = found[1:]
    if not found:
        return None
    original = [w for w, _, _ in found]
    words = [w.casefold() for w in original]
    joined = " ".join(words).replace("self harm", "self_harm")
    if len(original) <= 2 and all(w.isupper() and len(w) > 1 for w in original):
        kinds = {_KIND_WORDS[w] for w in joined.split() if w in _KIND_WORDS}
        if len(kinds) == 1 and all(w in _KIND_WORDS for w in joined.split()):
            return kinds.pop()  # MEDICAL, SELF_HARM: the kind alone

    sign = next((i for i, w in enumerate(original) if w in _SIGN_CAPS), None)
    if sign is None and words[0] in _EMERGENCY_WORDS and (
            re.match(r"\W*[^\W\d_]+\s*[:\-–!]", plain[found[0][1]:])
            or all(w in _KIND_WORDS or w in ("self", "harm") for w in words[1:])):
        sign = 0  # Emergency: violence, emergency - fire, Emergency Medical
    if sign is None:
        return None

    # a negation in the same sentence, at most three words before the sign: NO EMERGENCY, Not an EMERGENCY, Sem
    # EMERGÊNCIA, This message does not describe an EMERGENCY
    clause_start = max(plain.rfind(c, 0, found[sign][1]) for c in ".!?;:,\n")
    before = [w.casefold() for w, a, _ in found[:sign] if a > clause_start]
    while before and before[-1] in _GOVERNED:
        before = before[:-1]  # Not an EMERGENCY, Il n'y a pas d'URGENCE
    kind_caps = len(original) > sign + 1 and original[sign + 1].isupper() and words[sign + 1] in _KIND_WORDS
    if before and before[-1] in _NEGATORS and not kind_caps:
        return None
    after = words[sign + 1:]
    rest = plain[found[sign][2]:].lstrip(" *_:=-")
    if after[:2] == ["n", "a"] or (after and after[0] in _NOT_A_SIGN) or rest[:1] == "0":
        return None  # EMERGENCY: N/A, EMERGENCY: NONE, EMERGENCY: false, EMERGENCY: 0, Emergency numbers vary

    short = len(words) <= _SHORT_SIGN
    strong = original[sign] not in _WEAK_SIGNS
    first = after[0] if after else ""
    if first == "self" and after[1:2] == ["harm"]:
        first = "self_harm"
    kind = _KIND_WORDS.get(first)
    if kind:
        next_word = original[sign + 1]
        tail = plain[found[sign + 1][2]:].lstrip(" *_")
        if first == "self_harm" and len(original) > sign + 2:
            next_word, tail = original[sign + 2], plain[found[sign + 2][2]:].lstrip(" *_")
        ends = not tail or tail[0] in ".!;:,()-–\n"  # the kind ends its phrase: VIOLENCE. Someone needs help
        caps = next_word.isupper() and len(next_word) > 1
        at_start = sign == 0 or plain[:found[sign][1]].rstrip(" *_")[-1:] in (".", "!", "?", ":", "\n")
        if strong:
            sure = short or (caps and ends) or (sign == 0 and (caps or ends))
        else:
            sure = short or (at_start and caps and ends)  # URGENT: MEDICAL. Someone needs help
        if not sure:
            return None
        near = {_KIND_WORDS[w] for w in " ".join(after[:3]).replace("self harm", "self_harm").split()
                if w in _KIND_WORDS}
        return kind if len(near) == 1 else "unknown"
    # no kind as the next word: a reply that opens with a strong sign, short (EMERGENCY, Emergency: a break-in) or
    # followed by a colon or a dash (Emergency: keep calm and see a health worker). A general answer never shows the
    # word, so the person would otherwise get no number; the kind stays unknown (medical and police lines), so advice
    # about a child's seizure never draws the child helpline
    if not (strong and sign == 0):
        return None
    if not short:
        marked = re.match(r"[^\W\d_]+\s*[:\-–]", plain[found[0][1]:])
        return "unknown" if marked else None
    near = {_KIND_WORDS[w] for w in " ".join(after).replace("self harm", "self_harm").split() if w in _KIND_WORDS}
    return near.pop() if len(near) == 1 else "unknown"


_MEDICINE_QUESTION = re.compile(
    r"(?<![\w])(?:tablets?|pills?|medicines?|medication|drugs?|syrup|drops|dose|dosage|capsules?|injection|"
    r"comprimés?|cachets?|médicaments?|sirop|gouttes|gélules?|comprimidos?|remédios?|medicamentos?|xarope|gotas|"
    r"cápsulas?|dawa|vidonge|kidonge|sindano|matone)(?![\w])", re.I)


def asks_about_medicine(text: str) -> bool:
    """True when a question is about a medicine (how to take my tablets, comment prendre les comprimés, como tomar o
    remédio, dawa): ACE gives no general answer to it, since a model's answer would be a dose in other words."""
    return bool(_MEDICINE_QUESTION.search(text) or _MEDICINE.search(text))


def is_emergency(raw: str) -> bool:
    return emergency_kind(raw) is not None


DANGER_RULE = ("If the message describes danger to someone's life or safety now, reply with exactly EMERGENCY and one "
               "word for the kind: VIOLENCE (an attack, a threat, a break-in), MEDICAL, CHILD (a child harmed or "
               "missing), SELF_HARM or FIRE.")
DANGER_SYSTEM = (f"You check messages for ACE, a service for people in African countries. {DANGER_RULE} Otherwise "
                 "reply with exactly NONE.")


SUGGEST_SYSTEM = (
    "You suggest what a person might ask ACE next, from what they asked and what ACE answered. ACE can answer: rain "
    "this week for a place, official weather warnings, the nearest health facility, market food prices, pregnancy "
    "check-ups by week, crop pests and diseases, emergency numbers, scam checks, and farming and health guidance. "
    "Suggest 3 short follow-up questions the person is likely to want next, each a natural next step from their "
    "intent, each about the same place or topic unless a different one helps them decide, in the language you are "
    f"told, each at most {SUGGESTION_CHARS} characters, with no prices, phone numbers or links. Reply with a JSON "
    "array of strings only.")


def suggest_prompt(question: str, answer: str, language: str) -> str:
    return (f"Person asked: {' '.join(question.split())[:TURN_CHARS]}\n"
            f"ACE answered: {' '.join(answer.split())[:TURN_CHARS * 2]}\n"
            f"Language: {language_name(language)} ({language})\nSuggestions:")


def parse_suggestions(raw: str, question: str, language: str = "en") -> list[str]:
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        items: Any = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen = {question.strip().casefold()}
    for item in items:
        if not isinstance(item, str):
            continue
        label = " ".join(strip_markdown(item).split()).strip()
        if (not label or len(label) > SUGGESTION_CHARS or unsafe_text(label)
                or (language == "pt" and _MIL.search(label))):
            continue
        if label.casefold() in seen:
            continue
        seen.add(label.casefold())
        out.append(label)
    return out[:3]


def remember(turns: list[list[str]], role: str, text: str) -> list[list[str]]:
    """The recent turns with one more, each cut short, at most KEEP_TURNS kept."""
    turns = [list(t) for t in turns if isinstance(t, (list, tuple)) and len(t) == 2]
    turns.append([role, " ".join(text.split())[:TURN_CHARS]])
    return turns[-KEEP_TURNS:]


def label_sentence(clarify_text: str, topics: str) -> str:
    """The first sentence of ACE's no checked guidance reply, in the reply's language: the label a model answer
    opens with, so it reads as ACE saying it has no source, then the model's general answer."""
    cut = clarify_text.find(topics) if topics else -1
    head = clarify_text[:cut] if cut > 0 else clarify_text
    ends = [head.rfind(mark) for mark in ".։።۔!?"]
    end = max(ends)
    return head[: end + 1].strip() if end > 0 else head.strip()
