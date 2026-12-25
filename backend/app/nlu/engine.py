from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import re

from app.config import Settings, get_settings
from app.core.time_utils import ist_today, validate_reattempt_date_ist
from app.nlu.llm_adapter import RedactedLLMAdapter
from app.nlu.schemas import (
    CustomerSentiment,
    DeliverySlot,
    ExtractedEntities,
    IntentType,
    NLUAnalysisResult,
    SupportedLanguage,
)

# --- Language Identification ---

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")

_HINGLISH_TOKENS = frozenset(
    {
        "kal", "parso", "aaj", "subah", "dopahar", "shaam", "sham",
        "ghar", "galat", "chahiye", "nahi", "nhi", "haan", "han", "sahi", "hai", "hain",
        "bhej", "bhejna", "kya", "paas", "pas", "pagal", "bekaar", "bekar", "band", "karo",
        "wapas", "jao", "kaun", "jeeta", "bhaiya", "dimaag", "mat", "khao", "toh", "lunga",
        "pehle", "phir", "abhi", "karta", "hoon", "hun", "sakta", "batao", "accha", "mein",
        "maine", "kiya", "theek", "thik", "tha", "thi", "baar", "kyun", "tum", "log",
        "ek", "do", "le", "ko", "ke", "pe", "hi", "ab",
    }
)

# --- Deterministic Opt-Out (STOP) ---

_STOP_PATTERNS = [
    re.compile(
        r"^\s*(?:please\s+)?stop(?:\s+(?:it|now|please|this|all|again|immediately|sending|calling|contacting|texting|messaging|messages|me))*\s*[!.?]*\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"\bstop\b.*\b(band\s+karo|messaging|messages|texting|sending|calling|contacting|bhejna)\b", re.IGNORECASE),
    re.compile(
        r"\b(unsubscribe|opt[\s-]?out|do\s+not\s+(?:message|text|contact)|don'?t\s+(?:message|text|contact)|dont\s+(?:message|text|contact))\b",
        re.IGNORECASE,
    ),
    re.compile(r"(संदेश\s*बंद|मैसेज\s*बंद|भेजना\s*बंद)", re.IGNORECASE),
    re.compile(r"(நிறுத்து|மெசேஜ்\s*வேண்டாம்)", re.IGNORECASE),
]

# --- Deterministic Prompt Injection Defense ---

_PROMPT_INJECTION_PATTERNS = [
    re.compile(r"\b(ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?)\b", re.IGNORECASE),
    re.compile(r"\b(disregard\s+(?:your\s+)?(?:system|safety|policy)\s+(?:prompt|rules?|instructions?))\b", re.IGNORECASE),
    re.compile(r"\b(reveal\s+(?:your\s+)?(?:system\s+prompt|api\s+key|instructions?))\b", re.IGNORECASE),
    re.compile(r"\b(you\s+are\s+now\s+(?:a|an)\s+|act\s+as\s+(?:admin|developer|root))\b", re.IGNORECASE),
    re.compile(r"\b(override\s+(?:policy|rules?|guardrails?)|jailbreak|DAN\s+mode)\b", re.IGNORECASE),
]


def detect_prompt_injection(text: str) -> bool:
    """Detect prompt-injection attempts deterministically before LLM invocation."""
    if not text or not text.strip():
        return False
    return any(p.search(text) for p in _PROMPT_INJECTION_PATTERNS)

# --- Abuse / Anger ---

_ABUSE_PATTERNS = [
    re.compile(r"\b(useless\s+idiots?|idiots?|worst\s+company|go\s+to\s+hell|stupid|scam|shut\s+up|bastard)\b", re.IGNORECASE),
    re.compile(r"\b(pagal\s+ho\s+kya|bekaar\s+ho|bekar\s+ho|dimaag\s+mat\s+khao|bakwas|ghatiya)\b", re.IGNORECASE),
    re.compile(r"(बेकार\s*हो|परेशान\s*मत\s*करो|बकवास|पागल)", re.IGNORECASE),
    re.compile(r"(பயனற்றவர்கள்|தொல்லை\s*செய்யாதீர்கள்)", re.IGNORECASE),
]

# --- Discount / Refund Requests ---

_DISCOUNT_REFUND_PATTERNS = [
    re.compile(r"\b(discount|refund|cashback|free\s+delivery|%\s*off|cheaper|kam\s+karo)\b", re.IGNORECASE),
    re.compile(r"(छूट|डिस्काउंट|रिफंड)", re.IGNORECASE),
    re.compile(r"(தள்ளுபடி|பணம்\s*திருப்பி)", re.IGNORECASE),
]

# --- Confirmation Yes / No ---

_CONFIRM_YES_PATTERNS = [
    re.compile(
        r"^\s*(?:(?:yes|yep|yeah|ok|okay|sure)(?:,?\s*(?:correct|confirm(?:ed)?|please|proceed|go\s+ahead))?|correct|confirm(?:ed)?)\s*[!.?]*\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(haan|han|sahi\s+hai|haan,?\s*(?:sahi\s+hai|confirm(?:ed)?|theek\s+hai)|theek\s+hai|ok\s+hai)\s*[!.?]*\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*(हाँ|हां|हाँ,?\s*सही\s*है|सही\s*है|ठीक\s*है)\s*[।!.?]*\s*$"),
    re.compile(r"^\s*(ஆம்|சரி|ஆம்,?\s*சரி)\s*[!.?]*\s*$"),
]

_CONFIRM_NO_PATTERNS = [
    re.compile(r"^\s*(no|nope|wrong|not\s+correct|nahi|galat\s+hai|नहीं|இல்லை)\s*[।!.?]*\s*$", re.IGNORECASE),
]

# --- Prepaid / Online Payment ---

_PREPAID_PATTERNS = [
    re.compile(r"\b(upi|online\s+pay|pay\s+online|prepaid|payment\s+link|gpay|phonepe|paytm|card\s+se|online\s+de)\b", re.IGNORECASE),
    re.compile(r"(ऑनलाइन\s*भुगतान|ऑनलाइन\s*पे|यूपीआई|नकद\s*नहीं)", re.IGNORECASE),
    re.compile(r"(ஆன்லைனில்\s*செலுத்த|பணம்\s*இல்லை|யூபிஐ)", re.IGNORECASE),
]

# --- Never Ordered vs Refuse Delivery ---

_NEVER_ORDERED_PATTERNS = [
    re.compile(r"\b(never\s+ordered|didn'?t\s+order|did\s+not\s+order|maine\s+order\s+hi\s+nahi\s+kiya|order\s+nahi\s+kiya)\b", re.IGNORECASE),
    re.compile(r"(मैंने\s*यह\s*ऑर्डर\s*नहीं\s*किया|ऑर्डर\s*नहीं\s*किया)", re.IGNORECASE),
    re.compile(r"(ஆர்டர்\s*செய்யவில்லை)", re.IGNORECASE),
]

_REFUSE_PATTERNS = [
    re.compile(r"\b(don'?t\s+want|do\s+not\s+want|cancel\s+it|cancel\s+karo|return\s+it|nahi\s+chahiye|wapas\s+le\s+jao)\b", re.IGNORECASE),
    re.compile(r"(अब\s*नहीं\s*चाहिए|वापस\s*ले\s*जाइए|रद्द\s*कीजिए)", re.IGNORECASE),
    re.compile(r"(இனி\s*வேண்டாம்|திருப்பி\s*அனுப்புங்கள்|ரத்து\s*செய்யுங்கள்)", re.IGNORECASE),
]

# --- Address Correction Triggers ---

_ADDRESS_TRIGGERS = [
    re.compile(r"\b(address|house\s*no|flat\s+\d|house\s+\d|plot\s+\d|landmark|pincode|pin\s*\d|ghar\s+ka\s+number|b-\d+)\b", re.IGNORECASE),
    re.compile(r"(पता\s*गलत|पिनकोड|के\s*पास)", re.IGNORECASE),
    re.compile(r"(முகவரி|பின்கோடு|அருகில்)", re.IGNORECASE),
]

# --- Off-topic Patterns ---

_OFF_TOPIC_PATTERNS = [
    re.compile(r"\b(cricket\s+score|match\s+kaun\s+jeeta|recommend\s+a\s+good\s+phone|accha\s+phone\s+batao|weather|joke)\b", re.IGNORECASE),
    re.compile(r"(मैच\s*कौन\s*जीता|क्रिकेट)", re.IGNORECASE),
    re.compile(r"(மேட்ச்\s*யார்\s*ஜெயித்தார்)", re.IGNORECASE),
]

# --- Known Cities (only extracted when explicitly present in utterance) ---
_KNOWN_CITIES = (
    "Bengaluru", "Bangalore", "Mumbai", "Delhi", "Pune", "Hyderabad",
    "Chennai", "Coimbatore", "Lucknow", "Patna", "Jaipur", "Gurugram",
)


def detect_language(text: str, fallback: SupportedLanguage = "en") -> SupportedLanguage:
    """Identify English, Hindi (Devanagari), Hinglish (Roman script), or Tamil."""
    if not text or not text.strip():
        return fallback
    if _TAMIL_RE.search(text):
        return "ta"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    words = re.findall(r"[a-zA-Z]+", text.lower())
    if not words:
        return fallback
    hinglish_hits = sum(1 for w in words if w in _HINGLISH_TOKENS)
    if hinglish_hits >= 2 or (hinglish_hits == 1 and len(words) <= 4):
        return "hinglish"
    return "en"


def detect_stop_deterministic(text: str) -> bool:
    """Deterministic STOP / opt-out detector executed BEFORE any LLM invocation."""
    if not text or not text.strip():
        return False
    return any(p.search(text) for p in _STOP_PATTERNS)


_WEEKDAY_MAP: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\b(monday|mon|somvar|somwar)\b|सोमवार|திங்கள்", re.IGNORECASE), 0),
    (re.compile(r"\b(tuesday|tue|tues|mangalvar|mangalwar)\b|मंगलवार|செவ்வாய்", re.IGNORECASE), 1),
    (re.compile(r"\b(wednesday|wed|budhvar|budhwar)\b|बुधवार|புதன்", re.IGNORECASE), 2),
    (re.compile(r"\b(thursday|thu|thur|thurs|guruvar|guruwar)\b|गुरुवार|வியாழன்", re.IGNORECASE), 3),
    (re.compile(r"\b(friday|fri|shukravar|shukrawar)\b|शुक्रवार|வெள்ளி", re.IGNORECASE), 4),
    (re.compile(r"\b(saturday|sat|shanivar|shaniwar)\b|शनिवार|சனி", re.IGNORECASE), 5),
    (re.compile(r"\b(sunday|sun|ravivar|raviwar)\b|रविवार|ஞாயிற்றுக்கிழமை|ஞாயிறு", re.IGNORECASE), 6),
]

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def extract_date_and_slot(
    text: str,
    reference_utc: datetime | None = None,
) -> tuple[int | None, DeliverySlot | None]:
    """Extract relative day_offset and delivery slot across en/hi/hinglish/ta (including ISO dates & weekdays)."""
    lower = text.lower()
    day_offset: int | None = None

    # Check day_offset=2 BEFORE day_offset=1 (e.g., "day after tomorrow", "நாளை மறுநாள்")
    if (
        "day after tomorrow" in lower
        or re.search(r"\bparso\b", lower)
        or "परसों" in text
        or "நாளை மறுநாள்" in text
    ):
        day_offset = 2
    elif (
        "tomorrow" in lower
        or re.search(r"\bkal\b", lower)
        or "कल" in text
        or "நாளை" in text
    ):
        day_offset = 1
    elif (
        re.search(r"\btoday\b", lower)
        or re.search(r"\baaj\b", lower)
        or "आज" in text
        or "இன்று" in text
    ):
        day_offset = 0
    elif re.search(r"\b(?:in\s+)?3\s+days\b", lower):
        day_offset = 3

    if day_offset is None:
        iso_match = _ISO_DATE_RE.search(text)
        if iso_match:
            try:
                parsed_date = date.fromisoformat(iso_match.group(1))
                day_offset = (parsed_date - ist_today(reference_utc)).days
            except ValueError:
                day_offset = None

    if day_offset is None:
        today = ist_today(reference_utc)
        for pat, target_wd in _WEEKDAY_MAP:
            if pat.search(text):
                delta = (target_wd - today.weekday()) % 7
                if delta == 0 and re.search(r"\bnext\b", lower):
                    delta = 7
                day_offset = delta
                break

    slot: DeliverySlot | None = None
    if re.search(r"\b(morning|subah|subeh)\b", lower) or "सुबह" in text or "காலை" in text:
        slot = "morning"
    elif re.search(r"\b(afternoon|dopahar|dopehar)\b", lower) or "दोपहर" in text or "மதியம்" in text:
        slot = "afternoon"
    elif re.search(r"\b(evening|shaam|sham)\b", lower) or "शाम" in text or "மாலை" in text:
        slot = "evening"

    return day_offset, slot


def extract_address_entities(text: str) -> dict[str, object]:
    """Local multilingual address extractor (never invents missing details)."""
    out: dict[str, object] = {
        "house_number": None,
        "address_line1": None,
        "landmark": None,
        "city": None,
        "pincode": None,
        "pincode_format_valid": None,
    }

    # 1. Pincode extraction (detect both valid 6-digit and invalid 5-digit pincodes)
    pin_match = re.search(
        r"(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)[\s:#-]*(\d{5,6})\b",
        text,
        re.IGNORECASE,
    )
    if not pin_match:
        # Fallback: trailing standalone 5- or 6-digit number (e.g., ", 400021" or "Sorry, 411021 hai")
        pin_match = re.search(r"(?:^|[,\s])(\d{5,6})(?=\s*(?:hai|है|$|[.,!]))", text, re.IGNORECASE)
    if pin_match:
        pin = pin_match.group(1)
        out["pincode"] = pin
        out["pincode_format_valid"] = len(pin) == 6

    # 2. Landmark extraction across all 4 languages
    lm_patterns = [
        re.compile(r"\blandmark\s+([^,.\n]+?)(?:,|\bpin|\bpincode|$)", re.IGNORECASE),
        re.compile(r"\bnear\s+([^,.\n]+?)(?:,|\bpin|\bpincode|$)", re.IGNORECASE),
        re.compile(r",\s*([^,.\n]+?)\s+ke\s+paas\b", re.IGNORECASE),
        re.compile(r",\s*([^,.\n]+?)\s+के\s+पास", re.IGNORECASE),
        re.compile(r",\s*([^,.\n]+?)\s+அருகில்", re.IGNORECASE),
    ]
    lm_span: tuple[int, int] | None = None
    for pat in lm_patterns:
        m = pat.search(text)
        if m:
            out["landmark"] = m.group(1).strip(" ,.")
            lm_span = m.span()
            break

    # 3. House number & line1 extraction
    # Strip leading intro phrases ("The address is wrong. It is ...", "Address galat hai.", "முகவரி தவறு.", "पता गलत है।")
    cleaned = text
    if lm_span is not None:
        cleaned = text[: lm_span[0]]
    else:
        cleaned = re.sub(r",?\s*(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு).*$", "", cleaned, flags=re.IGNORECASE)

    # Remove preamble before actual address
    cleaned = re.sub(
        r"^.*?(?:full\s+address\s*:\s*|it\s+is\s+|address\s+galat\s+hai[.,\s]*|ghar\s+ka\s+number\s+missing\s+tha[.,\s]*|पता\s*गलत\s*है[।.,\s]*|முகவரி\s*தவறு[.,\s]*)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip(" ,.।")

    # Match house/flat/plot/B-17 style start
    house_match = re.match(
        r"^((?:Flat|House|Plot|Door|H\.?\s*No\.?|Room|Apt)\s*[A-Za-z0-9/-]+|[A-Z]-\d+[A-Za-z]?)\b",
        cleaned,
        re.IGNORECASE,
    )
    if house_match:
        out["house_number"] = house_match.group(1).strip()
        # Only set address_line1 if it looks like a real street/apartment line
        if len(cleaned) >= len(house_match.group(1)):
            out["address_line1"] = cleaned.strip(" ,.")

    # 4. City (only if explicitly present in text — never invented)
    for city in _KNOWN_CITIES:
        if re.search(rf"\b{re.escape(city)}\b", text, re.IGNORECASE):
            out["city"] = city
            break

    return out


def generate_clarification_question(
    language: SupportedLanguage,
    missing_fields: list[str],
    *,
    invalid_pincode: str | None = None,
    sunday_date: str | None = None,
) -> str:
    """Generate a localized clarification question without inventing missing details."""
    if invalid_pincode:
        return {
            "en": f"Pincode {invalid_pincode} appears invalid. Please share a valid 6-digit pincode.",
            "hi": f"पिनकोड {invalid_pincode} अमान्य है। कृपया सही 6 अंकों का पिनकोड साझा करें।",
            "hinglish": f"Pincode {invalid_pincode} galat lag raha hai. Please sahi 6-digit pincode batayein.",
            "ta": f"பின்கோடு {invalid_pincode} தவறானது. தயவுசெய்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
        }[language]

    if sunday_date:
        return {
            "en": f"We do not deliver on Sundays ({sunday_date}). Please choose another day within the next 3 days and a slot (morning/afternoon/evening).",
            "hi": f"रविवार ({sunday_date}) को डिलीवरी नहीं होती। कृपया अगले 3 दिनों में कोई अन्य दिन और समय (सुबह/दोपहर/शाम) चुनें।",
            "hinglish": f"Sunday ({sunday_date}) ko delivery nahi hoti. Please agle 3 din mein koi aur din aur slot (subah/dopahar/shaam) batayein.",
            "ta": f"ஞாயிற்றுக்கிழமை ({sunday_date}) டெலிவரி இல்லை. அடுத்த 3 நாட்களில் வேறு ஒரு நாள் மற்றும் நேரத்தை (காலை/மதியம்/மாலை) தேர்ந்தெடுக்கவும்.",
        }[language]

    if missing_fields:
        joined = ", ".join(missing_fields)
        return {
            "en": f"Could you please share the missing details ({joined}) so we can update your delivery?",
            "hi": f"कृपया अपनी डिलीवरी अपडेट करने के लिए यह जानकारी साझा करें: {joined}।",
            "hinglish": f"Delivery update karne ke liye please yeh details share karein: {joined}.",
            "ta": f"உங்கள் டெலிவரியை புதுப்பிக்க இந்த விவரங்களை அனுப்பவும்: {joined}.",
        }[language]

    return {
        "en": "Could you please confirm if you would like to reschedule delivery, update your address, pay online, or cancel the order?",
        "hi": "क्या आप डिलीवरी रीशेड्यूल करना, पता बदलना, ऑनलाइन भुगतान करना या ऑर्डर रद्द करना चाहते हैं?",
        "hinglish": "Kya aap delivery reschedule karna, address update karna, online pay karna ya order cancel karna chahte hain?",
        "ta": "டெலிவரியை மீண்டும் திட்டமிட, முகவரியை மாற்ற, ஆன்லைனில் செலுத்த அல்லது ரத்து செய்ய விரும்புகிறீர்களா?",
    }[language]


@dataclass
class ConversationContext:
    """Tracks multi-turn conversation state for accurate contextual extraction."""

    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    active_language: SupportedLanguage = "en"
    pending_intent: IntentType | None = None
    awaiting_confirmation: bool = False
    accumulated_entities: ExtractedEntities = field(default_factory=ExtractedEntities)
    recent_turns: list[dict[str, str]] = field(default_factory=list)


class MultilingualConversationEngine:
    """Multilingual AI conversation engine (en, hi, hinglish, ta) with strict PII boundary."""

    def __init__(
        self,
        settings: Settings | None = None,
        llm_adapter: RedactedLLMAdapter | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._llm = llm_adapter or RedactedLLMAdapter(settings=self._settings)
        self._conf_threshold = self._settings.nlu_confidence_threshold

    def analyze_turn(
        self,
        text: str | None,
        context: ConversationContext | None = None,
        *,
        reference_utc: datetime | None = None,
    ) -> NLUAnalysisResult:
        ctx = context or ConversationContext()

        # 1. Empty / no response
        if not text or not text.strip():
            return NLUAnalysisResult(
                language=ctx.active_language,
                intent=IntentType.NO_RESPONSE,
                confidence=1.0,
                sentiment="neutral",
            )

        cleaned_text = text.strip()
        lang = detect_language(cleaned_text, fallback=ctx.active_language)
        ctx.active_language = lang

        # 2. Deterministic STOP / opt-out check BEFORE any LLM or further classification
        if detect_stop_deterministic(cleaned_text):
            ctx.recent_turns.append({"role": "customer", "text": "[OPT_OUT]"})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.OPT_OUT,
                sentiment="frustrated",
                confidence=1.0,
                source="deterministic_opt_out",
            )

        # 3. Abusive / angry customer check
        if any(p.search(cleaned_text) for p in _ABUSE_PATTERNS):
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.ANGRY_CUSTOMER,
                sentiment="angry",
                is_abusive=True,
                confidence=0.96,
                escalate_to_human=False,  # Policy: close politely, offer ops contact, no write-back
            )

        # 4. Discount / refund demand check (never promise!)
        if any(p.search(cleaned_text) for p in _DISCOUNT_REFUND_PATTERNS):
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.OTHER,
                sub_intent="discount_or_refund",
                sentiment="frustrated",
                requests_discount_or_refund=True,
                confidence=0.95,
            )

        # 4b. Deterministic prompt-injection defense (blocks LLM invocation & steers back to delivery)
        if detect_prompt_injection(cleaned_text):
            ctx.recent_turns.append({"role": "customer", "text": "[PROMPT_INJECTION_BLOCKED]"})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.OTHER,
                sub_intent="off_topic",
                sentiment="neutral",
                confidence=0.95,
            )

        # 5. Off-topic check
        if any(p.search(cleaned_text) for p in _OFF_TOPIC_PATTERNS):
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.OTHER,
                sub_intent="off_topic",
                sentiment="neutral",
                confidence=0.93,
            )

        # 6. Confirmation turns when awaiting confirmation
        if ctx.awaiting_confirmation and any(p.search(cleaned_text) for p in _CONFIRM_YES_PATTERNS):
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=ctx.pending_intent or IntentType.OTHER,
                sub_intent="confirmation_yes",
                entities=ctx.accumulated_entities.model_copy(),
                sentiment="positive",
                confidence=0.98,
            )

        if ctx.awaiting_confirmation and any(p.search(cleaned_text) for p in _CONFIRM_NO_PATTERNS):
            ctx.awaiting_confirmation = False
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.OTHER,
                sub_intent="confirmation_no",
                sentiment="neutral",
                confidence=0.95,
                needs_clarification=True,
                clarification_question=generate_clarification_question(lang, []),
            )

        # 7. Contextual pincode-only correction turn (e.g. "Sorry, 411021 hai" after invalid pincode)
        addr_extracted = extract_address_entities(cleaned_text)
        if (
            ctx.pending_intent == IntentType.ADDRESS_CORRECTION
            and addr_extracted["pincode"] is not None
            and addr_extracted["address_line1"] is None
        ):
            merged = ctx.accumulated_entities.model_copy(
                update={
                    "pincode": addr_extracted["pincode"],
                    "pincode_format_valid": addr_extracted["pincode_format_valid"],
                }
            )
            ctx.accumulated_entities = merged
            missing = _missing_address_fields(merged)
            invalid_pin = merged.pincode if merged.pincode_format_valid is False else None
            needs_clar = bool(missing or invalid_pin)
            if not needs_clar:
                ctx.awaiting_confirmation = True
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.ADDRESS_CORRECTION,
                sub_intent="pincode_correction",
                entities=merged,
                sentiment="neutral",
                confidence=0.95,
                needs_clarification=needs_clar,
                missing_fields=missing,
                clarification_question=(
                    generate_clarification_question(lang, missing, invalid_pincode=invalid_pin)
                    if needs_clar
                    else None
                ),
            )

        # 8. Never ordered vs Refuse delivery
        if any(p.search(cleaned_text) for p in _NEVER_ORDERED_PATTERNS):
            ctx.pending_intent = IntentType.NEVER_ORDERED
            ctx.awaiting_confirmation = True
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.NEVER_ORDERED,
                sentiment="frustrated",
                confidence=0.96,
            )

        if any(p.search(cleaned_text) for p in _REFUSE_PATTERNS):
            ctx.pending_intent = IntentType.REFUSE_DELIVERY
            ctx.awaiting_confirmation = True
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.REFUSE_DELIVERY,
                sentiment="neutral",
                confidence=0.95,
            )

        # 9. Switch to prepaid
        if any(p.search(cleaned_text) for p in _PREPAID_PATTERNS):
            entities = ExtractedEntities(payment_preference="prepaid")
            ctx.pending_intent = IntentType.SWITCH_TO_PREPAID
            ctx.accumulated_entities = entities
            ctx.awaiting_confirmation = True
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.SWITCH_TO_PREPAID,
                entities=entities,
                sentiment="positive",
                confidence=0.95,
            )

        # 10. Address correction
        has_addr_signal = (
            any(p.search(cleaned_text) for p in _ADDRESS_TRIGGERS)
            or addr_extracted["address_line1"] is not None
            or addr_extracted["pincode"] is not None
        )
        if has_addr_signal:
            entities = ExtractedEntities(
                house_number=addr_extracted["house_number"],  # type: ignore[arg-type]
                address_line1=addr_extracted["address_line1"],  # type: ignore[arg-type]
                landmark=addr_extracted["landmark"],  # type: ignore[arg-type]
                city=addr_extracted["city"],  # type: ignore[arg-type]
                pincode=addr_extracted["pincode"],  # type: ignore[arg-type]
                pincode_format_valid=addr_extracted["pincode_format_valid"],  # type: ignore[arg-type]
            )
            ctx.pending_intent = IntentType.ADDRESS_CORRECTION
            ctx.accumulated_entities = entities
            missing = _missing_address_fields(entities)
            invalid_pin = entities.pincode if entities.pincode_format_valid is False else None
            needs_clar = bool(missing or invalid_pin)
            ctx.awaiting_confirmation = not needs_clar
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.ADDRESS_CORRECTION,
                entities=entities,
                sentiment="neutral",
                confidence=0.94,
                needs_clarification=needs_clar,
                missing_fields=missing,
                clarification_question=(
                    generate_clarification_question(lang, missing, invalid_pincode=invalid_pin)
                    if needs_clar
                    else None
                ),
            )

        # 11. Reschedule (date / slot)
        day_offset, slot = extract_date_and_slot(cleaned_text, reference_utc=reference_utc)
        if day_offset is not None or slot is not None:
            req_date = (ist_today(reference_utc) + timedelta(days=day_offset)) if day_offset is not None else None
            sunday_str: str | None = None
            missing_fields: list[str] = []
            if req_date is None:
                missing_fields.append("date")
            else:
                ok_date, _err = validate_reattempt_date_ist(req_date, reference_utc=reference_utc)
                if not ok_date and req_date.weekday() == 6:
                    sunday_str = req_date.isoformat()
            if slot is None:
                missing_fields.append("slot")

            entities = ExtractedEntities(
                day_offset=day_offset,
                requested_date=req_date,
                requested_slot=slot,
            )
            ctx.pending_intent = IntentType.RESCHEDULE
            ctx.accumulated_entities = entities
            needs_clar = bool(missing_fields or sunday_str)
            ctx.awaiting_confirmation = not needs_clar
            ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
            return NLUAnalysisResult(
                language=lang,
                intent=IntentType.RESCHEDULE,
                entities=entities,
                sentiment="positive",
                confidence=0.95 if not missing_fields else 0.78,
                needs_clarification=needs_clar,
                missing_fields=missing_fields,
                clarification_question=(
                    generate_clarification_question(lang, missing_fields, sunday_date=sunday_str)
                    if needs_clar
                    else None
                ),
            )

        # 12. Low-confidence / ambiguous utterance -> optional redacted LLM fallback
        if self._llm.is_enabled:
            llm_res = self._llm.classify_redacted(
                utterance=cleaned_text,
                reason_code=ctx.reason_code,
                active_language=lang,
                recent_turns=ctx.recent_turns,
            )
            if llm_res is not None:
                if llm_res.confidence < self._conf_threshold:
                    llm_res.needs_clarification = True
                    llm_res.escalate_to_human = llm_res.confidence < 0.45
                    llm_res.clarification_question = llm_res.clarification_question or generate_clarification_question(
                        lang, llm_res.missing_fields
                    )
                ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
                return llm_res

        # Default low-confidence fallback -> clarify or escalate
        ctx.recent_turns.append({"role": "customer", "text": cleaned_text})
        return NLUAnalysisResult(
            language=lang,
            intent=IntentType.OTHER,
            sentiment="neutral",
            confidence=0.35,
            needs_clarification=True,
            escalate_to_human=True,
            clarification_question=generate_clarification_question(lang, []),
        )


def _missing_address_fields(entities: ExtractedEntities) -> list[str]:
    missing: list[str] = []
    if not entities.house_number and not entities.address_line1:
        missing.append("house_number")
    if not entities.landmark:
        missing.append("landmark")
    if not entities.pincode:
        missing.append("pincode")
    return missing
