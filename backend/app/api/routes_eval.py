import logging
import threading
from typing import Any

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.orm import Session

from app.api.routes_chat import _reconstruct_context
from app.config import Settings, get_settings
from app.core.errors import NotFoundError, ServiceUnavailableError
from app.db.models import Conversation, ConversationMessage, NDREvent
from app.db.session import get_db
from app.decision.engine import DeterministicResolutionEngine
from app.ingestion.service import ingest_ndr_event
from app.nlu.engine import MultilingualConversationEngine
from app.nlu.schemas import IntentType, SupportedLanguage
from app.security.pii import PIIVault
from app.timeline.service import append_shipment_timeline_event
from app.tms.client import TMSClient, TMSClientError
from app.tms.rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger("app.api.eval")

# Exact required prefix: /api/eval
router = APIRouter(prefix="/api/eval", tags=["evaluation"])

# Ephemeral in-memory mapping (conversation_id -> api_key) so raw TMS keys are NEVER stored in DB tables
_KEY_LOCK = threading.Lock()
_SESSION_KEYS: dict[str, str] = {}
_KEY_LIMITERS: dict[str, SlidingWindowRateLimiter] = {}

# Reason-specific localized initial greetings
_REASON_GREETINGS: dict[str, dict[SupportedLanguage, str]] = {
    "CUSTOMER_NOT_REACHABLE": {
        "en": "Hi {name}, our courier could not reach you for your {brand} order ({awb}). Please share a convenient delivery day (today to 3 days ahead, no Sundays) and slot (morning/afternoon/evening). Reply STOP to opt out.",
        "hi": "नमस्ते {name}, आपका {brand} ऑर्डर ({awb}) डिलीवर नहीं हो सका क्योंकि फ़ोन/दरवाज़े पर संपर्क नहीं हो पाया। कृपया अगले 3 दिनों में (रविवार छोड़कर) सुविधाजनक दिन और समय (सुबह/दोपहर/शाम) बताएं। रोकने के लिए STOP लिखें।",
        "hinglish": "Hi {name}, aapka {brand} order ({awb}) deliver nahi ho paya kyunki contact nahi ho saka. Agle 3 din mein (Sunday chhodkar) koi din aur slot (subah/dopahar/shaam) batayein. STOP likhein opt-out ke liye.",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி செய்ய தொடர்பு கொள்ள முடியவில்லை. அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) வசதியான நாள் மற்றும் நேரத்தை (காலை/மதியம்/மாலை) அனுப்பவும். நிறுத்த STOP என அனுப்பவும்.",
    },
    "ADDRESS_ISSUE": {
        "en": "Hi {name}, our courier could not locate the address for your {brand} order ({awb}). Please share your complete address including house/flat number, nearby landmark, and 6-digit pincode. Reply STOP to opt out.",
        "hi": "नमस्ते {name}, आपके {brand} ऑर्डर ({awb}) का पता अधूरा/गलत था। कृपया मकान नंबर, नज़दीकी लैंडमार्क और 6 अंकों का पिनकोड साझा करें। रोकने के लिए STOP लिखें।",
        "hinglish": "Hi {name}, aapke {brand} order ({awb}) ka address incomplete tha. Please house/flat number, landmark aur 6-digit pincode share karein. STOP likhein opt-out ke liye.",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) முகவரி முழுமையாக இல்லை. வீட்டு எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும். நிறுத்த STOP என அனுப்பவும்.",
    },
    "COD_NOT_READY": {
        "en": "Hi {name}, cash was not ready for your {brand} COD order ({awb}, INR {cod}). Would you like to switch to online prepaid payment or schedule a re-attempt? Reply STOP to opt out.",
        "hi": "नमस्ते {name}, आपके {brand} COD ऑर्डर ({awb}, ₹{cod}) के लिए नकद तैयार नहीं था। क्या आप ऑनलाइन भुगतान (प्रीपेड) पर स्विच करना चाहते हैं या पुनः डिलीवरी शेड्यूल करना चाहते हैं? रोकने के लिए STOP लिखें।",
        "hinglish": "Hi {name}, aapke {brand} COD order ({awb}, Rs {cod}) ke liye cash ready nahi tha. Kya aap online prepaid payment par switch karna chahte hain ya re-attempt schedule karein? STOP likhein opt-out ke liye.",
        "ta": "வணக்கம் {name}, உங்கள் {brand} COD ஆர்டருக்கு ({awb}, ₹{cod}) பணம் தயாராக இல்லை. ஆன்லைன் கட்டணத்திற்கு மாற்ற வேண்டுமா அல்லது மீண்டும் டெலிவரி செய்ய வேண்டுமா? நிறுத்த STOP என அனுப்பவும்.",
    },
    "CUSTOMER_REFUSED": {
        "en": "Hi {name}, our courier noted that your {brand} order ({awb}) was refused at the door. Would you like us to cancel and return it, or schedule a re-attempt? Reply STOP to opt out.",
        "hi": "नमस्ते {name}, हमारे कूरियर ने बताया कि आपने {brand} ऑर्डर ({awb}) लेने से मना कर दिया। क्या आप इसे रद्द (वापस) करना चाहते हैं या पुनः डिलीवरी चाहते हैं? रोकने के लिए STOP लिखें।",
        "hinglish": "Hi {name}, courier ne bataya ki {brand} order ({awb}) refuse kiya gaya. Kya aap ise cancel/return karna chahte hain ya re-attempt? STOP likhein opt-out ke liye.",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) மறுக்கப்பட்டதாக பதிவு செய்யப்பட்டுள்ளது. இதை ரத்து செய்து திருப்பி அனுப்ப வேண்டுமா அல்லது மீண்டும் டெலிவரி செய்ய வேண்டுமா? நிறுத்த STOP என அனுப்பவும்.",
    },
    "FUTURE_DELIVERY_REQUESTED": {
        "en": "Hi {name}, you requested a later delivery for your {brand} order ({awb}). Please confirm your preferred day (today to 3 days ahead, no Sundays) and slot (morning/afternoon/evening). Reply STOP to opt out.",
        "hi": "नमस्ते {name}, आपने अपने {brand} ऑर्डर ({awb}) की डिलीवरी बाद में कराने का अनुरोध किया था। कृपया अगले 3 दिनों में (रविवार छोड़कर) दिन और समय (सुबह/दोपहर/शाम) बताएं। रोकने के लिए STOP लिखें।",
        "hinglish": "Hi {name}, aapne {brand} order ({awb}) ki delivery baad mein karane ko kaha tha. Agle 3 din mein (Sunday chhodkar) din aur slot (subah/dopahar/shaam) batayein. STOP likhein opt-out ke liye.",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) பின்னர் டெலிவரி செய்ய கேட்டிருந்தீர்கள். அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) நாள் மற்றும் நேரத்தை (காலை/மதியம்/மாலை) அனுப்பவும். நிறுத்த STOP என அனுப்பவும்.",
    },
}


class EvalCreateConversationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    awb: str = Field(min_length=1, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=256)


class EvalMessageItem(BaseModel):
    text: str


class EvalCreateConversationResponse(BaseModel):
    conversation_id: str
    messages: list[EvalMessageItem]


class EvalSendMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(default="", max_length=2000)


class EvalSendMessageResponse(BaseModel):
    messages: list[EvalMessageItem]


def build_eval_tms_client(api_key: str, settings: Settings) -> TMSClient:
    """Create a TMSClient sharing a per-API-key rate limiter (<= 30 req/min/key)."""
    with _KEY_LOCK:
        limiter = _KEY_LIMITERS.get(api_key)
        if limiter is None:
            limiter = SlidingWindowRateLimiter(
                max_requests=min(settings.tms_rate_limit_per_min, 30),
                window_seconds=60.0,
            )
            _KEY_LIMITERS[api_key] = limiter

    scoped_settings = settings.model_copy(update={"tms_api_key": SecretStr(api_key)})
    return TMSClient(settings=scoped_settings, rate_limiter=limiter, max_retries=4)


def _store_session_key(conv: Conversation, api_key: str, settings: Settings) -> None:
    """Cache key in memory and store Fernet-encrypted ciphertext on conversation for Render restart resilience.

    Raw plaintext API keys are NEVER stored in database tables.
    """
    with _KEY_LOCK:
        _SESSION_KEYS[conv.id] = api_key
    vault = PIIVault(settings.pii_encryption_key.get_secret_value(), app_env=settings.app_env)
    pending = dict(conv.pending_action_json or {})
    pending["_eval_key_enc"] = vault.encrypt(api_key)
    conv.pending_action_json = pending


def _get_session_key(conv: Conversation, settings: Settings) -> str | None:
    with _KEY_LOCK:
        cached = _SESSION_KEYS.get(conv.id)
    if cached:
        return cached
    pending = conv.pending_action_json or {}
    enc = pending.get("_eval_key_enc")
    if isinstance(enc, str) and enc:
        try:
            vault = PIIVault(settings.pii_encryption_key.get_secret_value(), app_env=settings.app_env)
            decrypted = vault.decrypt(enc)
            with _KEY_LOCK:
                _SESSION_KEYS[conv.id] = decrypted
            return decrypted
        except Exception:
            return None
    return None


@router.post("/conversations", response_model=EvalCreateConversationResponse, status_code=status.HTTP_200_OK)
def eval_start_conversation(
    body: EvalCreateConversationRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> EvalCreateConversationResponse:
    """Official evaluation endpoint: fetch shipment NDR from TMS using supplied key and start conversation."""
    with build_eval_tms_client(body.tms_api_key, settings) as tms:
        try:
            page = tms.list_ndr(status="open", page=1, per_page=10, awb=body.awb)
            if not page.data:
                page = tms.list_ndr(status="closed", page=1, per_page=10, awb=body.awb)
        except TMSClientError as exc:
            raise ServiceUnavailableError(f"Unable to fetch NDR for AWB {body.awb} from TMS.") from exc

    if not page.data:
        raise NotFoundError(f"No NDR event found in TMS for AWB {body.awb}.")

    ndr_event = page.data[0]
    ing = ingest_ndr_event(db, ndr_event, source="eval_api", tms_status="open", settings=settings)
    conv = db.get(Conversation, ing.conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation could not be initialized for AWB {body.awb}.")

    _store_session_key(conv, body.tms_api_key, settings)

    # Respect pre-existing opt-out suppression
    if conv.state == "SUPPRESSED_OPT_OUT" or conv.state == "OPTED_OUT":
        return EvalCreateConversationResponse(conversation_id=conv.id, messages=[])

    lang: SupportedLanguage = (
        conv.active_language if conv.active_language in {"en", "hi", "hinglish", "ta"} else "en"  # type: ignore[assignment]
    )
    templates = _REASON_GREETINGS.get(ndr_event.reason_code, _REASON_GREETINGS["CUSTOMER_NOT_REACHABLE"])
    greeting_text = templates[lang].format(
        name=ndr_event.customer.name,
        brand=ndr_event.brand,
        awb=ndr_event.awb,
        cod=ndr_event.cod_amount,
    )

    if conv.state == "QUEUED":
        conv.state = "OUTREACH_SENT"
    db.add(
        ConversationMessage(
            conversation_id=conv.id,
            direction="outbound",
            sender_type="ai",
            content=greeting_text,
            detected_language=lang,
        )
    )
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="AGENT_REPLY",
        actor_type="ai",
        payload={"language": lang, "text": greeting_text},
    )
    db.commit()

    return EvalCreateConversationResponse(
        conversation_id=conv.id,
        messages=[EvalMessageItem(text=greeting_text)],
    )


@router.post("/conversations/{conversation_id}/messages", response_model=EvalSendMessageResponse)
def eval_send_message(
    conversation_id: str,
    body: EvalSendMessageRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> EvalSendMessageResponse:
    """Official evaluation endpoint: process one customer turn synchronously including TMS write-backs."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Evaluation conversation {conversation_id} not found.")

    api_key = _get_session_key(conv, settings) or settings.tms_api_key.get_secret_value().strip()
    if not api_key:
        raise ServiceUnavailableError("No TMS API key associated with this evaluation conversation.")

    ndr = db.get(NDREvent, conv.ndr_id)
    ctx = _reconstruct_context(db, conv, ndr)
    nlu_engine = MultilingualConversationEngine(settings=settings)
    nlu_result = nlu_engine.analyze_turn(body.text, ctx)

    if body.text.strip():
        db.add(
            ConversationMessage(
                conversation_id=conv.id,
                direction="inbound",
                sender_type="customer",
                content=body.text.strip(),
                detected_language=nlu_result.language,
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="CUSTOMER_MESSAGE",
            actor_type="customer",
            payload={"language": nlu_result.language, "text": body.text.strip()},
        )
        db.commit()

    with build_eval_tms_client(api_key, settings) as tms:
        res_engine = DeterministicResolutionEngine(tms)
        decision = res_engine.process_nlu_result(db, conv.id, nlu_result)

    db.refresh(conv)
    if conv.state == "ACTIVE_AI" and nlu_result.intent == IntentType.ADDRESS_CORRECTION:
        existing_pending = dict(conv.pending_action_json or {})
        existing_pending["_draft_intent"] = nlu_result.intent.value
        existing_pending["_draft_entities"] = nlu_result.entities.model_dump(mode="json")
        conv.pending_action_json = existing_pending
        db.commit()
    elif conv.state in {"RESOLVED", "OPTED_OUT", "CLOSED_POLITELY"}:
        # Scrub ephemeral encrypted eval key once conversation reaches terminal state
        if conv.pending_action_json and "_eval_key_enc" in conv.pending_action_json:
            cleaned = {k: v for k, v in conv.pending_action_json.items() if k != "_eval_key_enc"}
            conv.pending_action_json = cleaned or None
            db.commit()
    elif conv.state == "AWAITING_CONFIRMATION":
        # Preserve encrypted eval key across restart while awaiting confirmation
        if conv.pending_action_json and "_eval_key_enc" not in conv.pending_action_json:
            _store_session_key(conv, api_key, settings)
            db.commit()

    replies: list[EvalMessageItem] = []
    if decision.reply_text:
        db.add(
            ConversationMessage(
                conversation_id=conv.id,
                direction="outbound",
                sender_type="ai",
                content=decision.reply_text,
                detected_language=nlu_result.language,
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="AGENT_REPLY",
            actor_type="ai",
            payload={"language": nlu_result.language, "text": decision.reply_text},
        )
        db.commit()
        replies.append(EvalMessageItem(text=decision.reply_text))

    return EvalSendMessageResponse(messages=replies)
