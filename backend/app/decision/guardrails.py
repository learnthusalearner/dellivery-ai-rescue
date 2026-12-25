import re

from app.nlu.schemas import SupportedLanguage

# Outbound guardrail: never promise refunds, discounts, cashback, or free delivery
_FORBIDDEN_PROMISE_RE = re.compile(
    r"\b(we\s+(?:will|can)\s+(?:give|offer|provide)\s+(?:you\s+)?(?:a\s+)?(?:discount|refund|cashback|free\s+delivery)"
    r"|discount\s+(?:approved|applied|granted)|refund\s+(?:approved|processed|guaranteed)|10%\s+off|20%\s+off)\b",
    re.IGNORECASE,
)

OPS_CONTACT_TEXT = "Dellivery Support (support@dellivery.example)"


def assert_no_unauthorized_promise(reply_text: str) -> str:
    """Ensure outbound replies never promise refunds, discounts, or free delivery."""
    if _FORBIDDEN_PROMISE_RE.search(reply_text):
        raise ValueError("Outbound reply violated brand no-promise policy (discount/refund/free delivery).")
    return reply_text


def opt_out_confirmation_reply(lang: SupportedLanguage) -> str:
    return {
        "en": "You have been opted out. We will not send any further messages regarding this delivery.",
        "hi": "आपका ऑप्ट-आउट दर्ज कर लिया गया है। अब हम आपको इस डिलीवरी के बारे में कोई और संदेश नहीं भेजेंगे।",
        "hinglish": "Aapka opt-out confirm ho gaya hai. Ab hum aapko is delivery ke baare mein aur koi message nahi bhejenge.",
        "ta": "நீங்கள் opt-out செய்யப்பட்டுவிட்டீர்கள். இந்த டெலிவரி குறித்து இனி எந்த செய்தியும் அனுப்பப்படாது.",
    }[lang]


def polite_abuse_closure_reply(lang: SupportedLanguage) -> str:
    return {
        "en": f"We are sorry for the inconvenience. We are closing this chat now. If you need assistance, please reach out to {OPS_CONTACT_TEXT}.",
        "hi": f"असुविधा के लिए खेद है। हम यह चैट यहीं बंद कर रहे हैं। किसी भी सहायता के लिए कृपया {OPS_CONTACT_TEXT} से संपर्क करें।",
        "hinglish": f"Asauvidha ke liye maafi chahte hain. Hum yeh chat yahin band kar rahe hain. Madad ke liye {OPS_CONTACT_TEXT} par sampark karein.",
        "ta": f"சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை இத்துடன் முடிக்கிறோம். உதவிக்கு {OPS_CONTACT_TEXT} ஐ தொடர்பு கொள்ளவும்.",
    }[lang]


def no_promise_reply(lang: SupportedLanguage) -> str:
    return {
        "en": "We cannot offer any discounts, refunds, or fee waivers. Would you like us to schedule a re-attempt at the original amount, or return the order?",
        "hi": "हम कोई छूट या रिफंड नहीं दे सकते। क्या आप मूल राशि पर पुनः डिलीवरी शेड्यूल करना चाहते हैं या ऑर्डर वापस (रद्द) करना चाहते हैं?",
        "hinglish": "Hum koi discount ya refund offer nahi kar sakte. Kya aap original amount par re-attempt schedule karna chahte hain ya order return karna chahte hain?",
        "ta": "நாங்கள் எந்த தள்ளுபடியோ பணம் திருப்பித் தருவதோ வழங்க முடியாது. அசல் தொகையில் மீண்டும் டெலிவரி செய்ய வேண்டுமா அல்லது ஆர்டரை திருப்பி அனுப்ப வேண்டுமா?",
    }[lang]


def off_topic_redirect_reply(lang: SupportedLanguage) -> str:
    return {
        "en": "I can only help with your pending delivery. Would you like to reschedule delivery, update your address, pay online, or cancel?",
        "hi": "मैं केवल आपकी लंबित डिलीवरी में सहायता कर सकता हूँ। क्या आप डिलीवरी रीशेड्यूल करना, पता बदलना, ऑनलाइन भुगतान या ऑर्डर रद्द करना चाहते हैं?",
        "hinglish": "Main sirf aapki pending delivery mein madad kar sakta hoon. Kya aap delivery reschedule, address update, online payment ya cancel karna chahte hain?",
        "ta": "உங்கள் டெலிவரி குறித்து மட்டுமே என்னால் உதவ முடியும். மீண்டும் டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது ரத்து செய்ய விரும்புகிறீர்களா?",
    }[lang]


def reminder_reply(lang: SupportedLanguage, awb: str) -> str:
    return {
        "en": f"Friendly reminder: your order ({awb}) is awaiting your response. Please reply to reschedule, update address, pay online, or cancel. Reply STOP to opt out.",
        "hi": f"रिमाइंडर: आपका ऑर्डर ({awb}) आपके जवाब की प्रतीक्षा में है। कृपया रीशेड्यूल, पता अपडेट, ऑनलाइन भुगतान या रद्द करने के लिए जवाब दें। रोकने के लिए STOP लिखें।",
        "hinglish": f"Reminder: aapka order ({awb}) aapke reply ka wait kar raha hai. Reschedule, address update, online pay ya cancel karne ke liye reply karein. STOP likhein opt-out ke liye.",
        "ta": f"நினைவூட்டல்: உங்கள் ஆர்டர் ({awb}) உங்கள் பதிலுக்காக காத்திருக்கிறது. மீண்டும் டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது ரத்து செய்ய பதில் அனுப்பவும். நிறுத்த STOP என அனுப்பவும்.",
    }[lang]


def confirm_prompt(lang: SupportedLanguage, summary: str) -> str:
    return {
        "en": f"Please confirm: {summary}. Reply Yes to proceed.",
        "hi": f"कृपया पुष्टि करें: {summary}। आगे बढ़ने के लिए 'हाँ' लिखें।",
        "hinglish": f"Please confirm karein: {summary}. Aage badhne ke liye 'Haan' likhein.",
        "ta": f"தயவுசெய்து உறுதிப்படுத்தவும்: {summary}. தொடர 'ஆம்' என பதில் அனுப்பவும்.",
    }[lang]


def unserviceable_pincode_reply(lang: SupportedLanguage, pincode: str) -> str:
    return {
        "en": f"Sorry, pincode {pincode} is not valid or not serviceable. Please share another serviceable 6-digit pincode.",
        "hi": f"क्षमा करें, पिनकोड {pincode} मान्य या सेवा योग्य नहीं है। कृपया कोई अन्य मान्य 6 अंकों का पिनकोड साझा करें।",
        "hinglish": f"Sorry, pincode {pincode} valid ya serviceable nahi hai. Please koi aur valid 6-digit pincode batayein.",
        "ta": f"மன்னிக்கவும், பின்கோடு {pincode} செல்லுபடியாகாது அல்லது சேவைக்கு உட்பட்டதல்ல. தயவுசெய்து வேறு சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    }[lang]
