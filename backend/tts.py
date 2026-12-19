"""In-memory server-side speech generation; no audio files are written."""

VOICE_BY_LOCALE = {
    "en-IN": "en-IN-NeerjaNeural",
    "ta-IN": "ta-IN-PallaviNeural",
}


async def synthesize_speech(text: str, locale: str) -> bytes:
    """Generate MP3 bytes for one reply, keeping the audio only in memory."""
    from edge_tts import Communicate

    voice = VOICE_BY_LOCALE.get(locale, VOICE_BY_LOCALE["en-IN"])
    communicate = Communicate(text, voice)
    chunks: list[bytes] = []
    async for event in communicate.stream():
        if event.get("type") == "audio":
            chunks.append(event["data"])
    audio = b"".join(chunks)
    if not audio:
        raise RuntimeError("TTS returned no audio data")
    return audio
