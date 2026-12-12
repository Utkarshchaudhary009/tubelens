from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, Field

PREFIX_META: dict[str, tuple[str, str, str, str, str]] = {
    # prefix -> (lang_code, language_name, accent, gender, default_sample)
    "af": (
        "en-us",
        "English (US)",
        "American",
        "female",
        "The rain tapped softly against the library window as the old clock struck midnight.",
    ),
    "am": (
        "en-us",
        "English (US)",
        "American",
        "male",
        "The rain tapped softly against the library window as the old clock struck midnight.",
    ),
    "bf": (
        "en-gb",
        "English (UK)",
        "British",
        "female",
        "The rain tapped softly against the library window as the old clock struck midnight.",
    ),
    "bm": (
        "en-gb",
        "English (UK)",
        "British",
        "male",
        "The rain tapped softly against the library window as the old clock struck midnight.",
    ),
    "ef": (
        "es",
        "Spanish",
        "Spanish",
        "female",
        "La lluvia golpeaba suavemente la ventana de la biblioteca cuando el reloj dio la medianoche.",
    ),
    "em": (
        "es",
        "Spanish",
        "Spanish",
        "male",
        "La lluvia golpeaba suavemente la ventana de la biblioteca cuando el reloj dio la medianoche.",
    ),
    "ff": (
        "fr-fr",
        "French",
        "French",
        "female",
        "La pluie frappait doucement la fenêtre de la bibliothèque lorsque l'horloge sonna minuit.",
    ),
    "fm": (
        "fr-fr",
        "French",
        "French",
        "male",
        "La pluie frappait doucement la fenêtre de la bibliothèque lorsque l'horloge sonna minuit.",
    ),
    "hf": (
        "hi",
        "Hindi",
        "Indian",
        "female",
        "आधी रात को जब पुरानी घड़ी ने बारह बजाए, तो पुस्तकालय की खिड़की पर बारिश की बूंदें गिर रही थीं।",
    ),
    "hm": (
        "hi",
        "Hindi",
        "Indian",
        "male",
        "आधी रात को जब पुरानी घड़ी ने बारह बजाए, तो पुस्तकालय की खिड़की पर बारिश की बूंदें गिर रही थीं।",
    ),
    "if": (
        "it",
        "Italian",
        "Italian",
        "female",
        "La pioggia batteva piano sulla finestra della biblioteca quando il vecchio orologio suonò mezzanotte.",
    ),
    "im": (
        "it",
        "Italian",
        "Italian",
        "male",
        "La pioggia batteva piano sulla finestra della biblioteca quando il vecchio orologio suonò mezzanotte.",
    ),
    "jf": (
        "ja",
        "Japanese",
        "Japanese",
        "female",
        "真夜中を告げる古い時計の音とともに、雨が図書館の窓を静かに叩いていた。",
    ),
    "jm": (
        "ja",
        "Japanese",
        "Japanese",
        "male",
        "真夜中を告げる古い時計の音とともに、雨が図書館の窓を静かに叩いていた。",
    ),
    "pf": (
        "pt-br",
        "Portuguese (BR)",
        "Brazilian",
        "female",
        "A chuva batia suavemente na janela da biblioteca quando o velho relógio bateu meia-noite.",
    ),
    "pm": (
        "pt-br",
        "Portuguese (BR)",
        "Brazilian",
        "male",
        "A chuva batia suavemente na janela da biblioteca quando o velho relógio bateu meia-noite.",
    ),
    "zf": (
        "cmn",
        "Mandarin Chinese",
        "Mandarin",
        "female",
        "午夜的钟声响起时，细雨轻轻敲打着图书馆的窗户。",
    ),
    "zm": (
        "cmn",
        "Mandarin Chinese",
        "Mandarin",
        "male",
        "午夜的钟声响起时，细雨轻轻敲打着图书馆的窗户。",
    ),
}

# Canonical 54 preset voices in kokoro-v1.0 (voices-v1.0.bin)
CANONICAL_VOICE_IDS: tuple[str, ...] = (
    "af_alloy",
    "af_aoede",
    "af_bella",
    "af_heart",
    "af_jessica",
    "af_kore",
    "af_nicole",
    "af_nova",
    "af_river",
    "af_sarah",
    "af_sky",
    "am_adam",
    "am_echo",
    "am_eric",
    "am_fenrir",
    "am_liam",
    "am_michael",
    "am_onyx",
    "am_puck",
    "am_santa",
    "bf_alice",
    "bf_emma",
    "bf_isabella",
    "bf_lily",
    "bm_daniel",
    "bm_fable",
    "bm_george",
    "bm_lewis",
    "ef_dora",
    "em_alex",
    "em_santa",
    "ff_siwis",
    "hf_alpha",
    "hf_beta",
    "hm_omega",
    "hm_psi",
    "if_sara",
    "im_nicola",
    "jf_alpha",
    "jf_gongitsune",
    "jf_nezumi",
    "jf_tebukuro",
    "jm_kumo",
    "pf_dora",
    "pm_alex",
    "pm_santa",
    "zf_xiaobei",
    "zf_xiaoni",
    "zf_xiaoxiao",
    "zf_xiaoyi",
    "zm_yunjian",
    "zm_yunxi",
    "zm_yunxia",
    "zm_yunyang",
)


class VoiceInfo(BaseModel):
    id: str
    name: str
    engine: str = "kokoro-onnx"
    language: str
    language_name: str
    accent: str
    gender: str
    sample_text: str
    available: bool = True
    preview_url: str = Field(description="Relative URL to audition this voice")


def voice_info_from_id(voice_id: str, *, available: bool = True) -> VoiceInfo:
    """Build structured VoiceInfo metadata from a Kokoro voice identifier."""
    prefix = voice_id[:2].lower()
    raw_name = voice_id.split("_", 1)[1] if "_" in voice_id else voice_id
    name = raw_name.replace("-", " ").title()
    lang, lang_name, accent, gender, sample = PREFIX_META.get(
        prefix,
        (
            "en-us",
            "English (US)",
            "Standard",
            "unknown",
            "The rain tapped softly against the library window as the old clock struck midnight.",
        ),
    )
    return VoiceInfo(
        id=voice_id,
        name=name,
        language=lang,
        language_name=lang_name,
        accent=accent,
        gender=gender,
        sample_text=sample,
        available=available,
        preview_url=f"/api/v1/tts/voices/{voice_id}/preview",
    )


def build_voice_catalog(loaded_ids: Sequence[str] | None = None) -> list[VoiceInfo]:
    """Return sorted VoiceInfo entries for loaded voices (or the 54 canonical voices)."""
    ids = sorted(loaded_ids) if loaded_ids else list(CANONICAL_VOICE_IDS)
    loaded_set = set(loaded_ids) if loaded_ids is not None else None
    return [
        voice_info_from_id(
            vid,
            available=True if loaded_set is None else (vid in loaded_set),
        )
        for vid in ids
    ]
