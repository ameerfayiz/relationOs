"""Speech-to-text. Groq whisper-large-v3-turbo, configured in config.yaml.

Contract: transcribe(data: bytes, filename: str) -> str
Swap for on-device whisper.cpp in the Android port; nothing downstream changes.
"""
from __future__ import annotations

import secrets

from .llm import post

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]
              ) -> tuple[bytes, str]:
    """Encode multipart/form-data. files: name -> (filename, data, mimetype)."""
    boundary = "----sb" + secrets.token_hex(12)
    out = bytearray()
    for name, value in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; "
                f"name=\"{name}\"\r\n\r\n{value}\r\n").encode()
    for name, (fn, data, mime) in files.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; "
                f"name=\"{name}\"; filename=\"{fn}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class GroqTranscriber:
    def __init__(self, api_key: str, model: str = "whisper-large-v3-turbo"):
        self.api_key = api_key
        self.model = model

    def transcribe(self, data: bytes, filename: str = "audio.ogg") -> str:
        body, ctype = multipart(
            {"model": self.model, "temperature": "0",
             "response_format": "verbose_json"},
            {"file": (filename, data, "application/octet-stream")})
        data = post(GROQ_STT_URL, body,
                    {"Content-Type": ctype,
                     "Authorization": f"Bearer {self.api_key}"})
        return data.get("text", "").strip()
