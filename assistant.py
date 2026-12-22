import base64
import re
import threading

from brain import ask_ai, generate_audio_b64, generate_image
from conversation import conversation_manager
from memory import remember_fact
from screen_vision import capture_screen, screen_observer, should_attach_screen
from tool_registry import tool_registry


_REMEMBER_REQUEST = re.compile(
    r"^(?:please\s+)?(?:remember(?:\s+that)?|don't\s+forget(?:\s+that)?)\s+(.+)$",
    re.IGNORECASE,
)
_IMAGE_GEN_INTENT = re.compile(
    r"^(?:please\s+)?(?:generat[ea]?|genrate|creat[ea]?|draw|mak[ea]?|paint|render|design)a?\s+"
    r"(?:me\s+)?(?:an?\s+)?(?:images?|imge|pictures?|pictue|photos?|illustrations?|artworks?|wallpapers?|posters?|logos?|avatars?)"
    r"(?:\s+(?:of|showing|with|depicting|for|about))?\s*[:\-]?\s*(.+)$",
    re.IGNORECASE,
)
_IMAGE_GEN_SUFFIX_INTENT = re.compile(
    r"^(?:please\s+)?(?:generat[ea]?|genrate|creat[ea]?|draw|mak[ea]?|paint|render|design)a?\s+"
    r"(?:me\s+)?(?:an?\s+)?(.+?)\s+"
    r"(?:images?|imge|pictures?|pictue|photos?|illustrations?|artworks?|wallpapers?|posters?|logos?|avatars?)\.?$",
    re.IGNORECASE,
)
_DRAW_DIRECT_INTENT = re.compile(
    r"^(?:please\s+)?(?:draw|paint)\s+(?:me\s+)?(?:an?\s+)?(.+)$",
    re.IGNORECASE,
)
_AUDIO_GEN_INTENT = re.compile(
    r"^(?:please\s+)?(?:generate|create|make|export|save|synthesize)\s+"
    r"(?:me\s+)?(?:an?\s+)?(?:audio|mp3|wav|voice|speech|narration)\s*"
    r"(?:file|clip|track|recording)?\s*(?:saying|reading|of|with|for|:)?\s*(.+)$",
    re.IGNORECASE,
)
_AUDIO_GEN_SUFFIX_INTENT = re.compile(
    r"^(?:please\s+)?(?:generate|create|make|export|save|synthesize)\s+"
    r"(?:me\s+)?(?:an?\s+)?(.+?)\s+"
    r"(?:audio|mp3|wav|voice|speech|narration)(?:\s+(?:file|clip|track|recording))?\.?$",
    re.IGNORECASE,
)
_NON_IMAGE_DRAW_TERMS = re.compile(
    r"\b(?:conclusion|attention|line|diagram|flowchart|mermaid|chart|graph|table|code|script)\b",
    re.IGNORECASE,
)
_request_lock = threading.Lock()
_media_lock = threading.Lock()
_last_generated_media: dict = {}


def consume_last_generated_media() -> dict:
    """Return and clear any media generated during the most recent process_message call."""
    with _media_lock:
        data = dict(_last_generated_media)
        _last_generated_media.clear()
        return data


def _set_last_generated_media(**kwargs) -> None:
    with _media_lock:
        _last_generated_media.clear()
        _last_generated_media.update({k: v for k, v in kwargs.items() if v is not None})


def _extract_image_prompt(text: str) -> str:
    match = _IMAGE_GEN_INTENT.match(text)
    if match:
        return match.group(1).strip().strip('"').strip("'")
    suffix_match = _IMAGE_GEN_SUFFIX_INTENT.match(text)
    if suffix_match and not _NON_IMAGE_DRAW_TERMS.search(text):
        return suffix_match.group(1).strip().strip('"').strip("'")
    direct = _DRAW_DIRECT_INTENT.match(text)
    if direct and not _NON_IMAGE_DRAW_TERMS.search(text):
        return direct.group(1).strip().strip('"').strip("'")
    return ""


def _extract_audio_text(text: str) -> str:
    match = _AUDIO_GEN_INTENT.match(text)
    if not match:
        match = _AUDIO_GEN_SUFFIX_INTENT.match(text)
    if not match:
        return ""
    body = match.group(1).strip()
    if (body.startswith('"') and body.endswith('"')) or (body.startswith("'") and body.endswith("'")):
        body = body[1:-1].strip()
    return body


def process_message(
    message: str,
    provider: str = "auto",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
    nvidia_model: str = None,
) -> str:
    with _request_lock:
        return _process_message(
            message,
            provider,
            image_bytes=image_bytes,
            image_mime=image_mime,
            nvidia_model=nvidia_model,
        )


def _process_message(
    message: str,
    provider: str,
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
    nvidia_model: str = None,
) -> str:
    text = (message or "").strip()
    if not text:
        return ""

    _set_last_generated_media()
    previous_history = conversation_manager.history()
    context = conversation_manager.context()
    conversation_manager.add_user_message(text)

    try:
        confirmation_response = tool_registry.resolve_confirmation(text)
        remember_match = _REMEMBER_REQUEST.match(text)
        image_prompt = _extract_image_prompt(text) if not image_bytes else ""
        audio_prompt = _extract_audio_text(text) if not image_prompt else ""

        if confirmation_response is not None:
            response = confirmation_response
        elif remember_match:
            fact = remember_match.group(1).strip().rstrip(".!?")
            remember_fact(fact)
            try:
                from cloud_memory import cerebro
                cerebro.add(fact, category="user")
            except Exception:
                pass
            response = "Noted. I’ll remember that."
        elif image_prompt:
            img_bytes, mime_type, used_provider = generate_image(
                image_prompt,
                provider=provider,
            )
            _set_last_generated_media(
                generated_image_b64=base64.b64encode(img_bytes).decode("ascii"),
                generated_image_mime=mime_type,
            )
            response = f"Visual rendered via {used_provider} for: {image_prompt}"
        elif audio_prompt:
            audio_b64, audio_mime = generate_audio_b64(audio_prompt)
            ext = "wav" if "wav" in audio_mime else "mp3"
            _set_last_generated_media(
                generated_audio_b64=audio_b64,
                generated_audio_mime=audio_mime,
                generated_audio_filename=f"ultron_audio.{ext}",
            )
            response = f"Audio file synthesized ({audio_mime})."
        else:
            response = None
            if not _is_compound_request(text):
                response = tool_registry.execute_native_command(text, context=context)
            if not response:
                ai_context = context
                try:
                    from cloud_memory import cerebro
                    mem_ctx = cerebro.context_block(text, top_k=5)
                    if mem_ctx:
                        ai_context = (
                            f"{ai_context}\n\n{mem_ctx}" if ai_context else mem_ctx
                        )
                except Exception:
                    pass
                try:
                    screen_ctx = screen_observer.build_context_block(include_uia=True)
                    if screen_ctx:
                        ai_context = (
                            f"{ai_context}\n\n{screen_ctx}" if ai_context else screen_ctx
                        )
                except Exception:
                    pass

                try:
                    from brain import _should_web_research, _quick_web_research
                    if _should_web_research(text):
                        web_ctx = _quick_web_research(text)
                        if web_ctx:
                            ai_context = (
                                f"{ai_context}\n\n{web_ctx}" if ai_context else web_ctx
                            )
                except Exception:
                    pass

                captured = None
                if image_bytes:
                    captured = (image_bytes, image_mime or "image/jpeg")
                else:
                    try:
                        if should_attach_screen(
                            text, watch_enabled=screen_observer.watch_enabled
                        ):
                            captured = capture_screen()
                    except Exception:
                        captured = None

                if captured:
                    response = ask_ai(
                        text,
                        provider,
                        history=previous_history,
                        context=ai_context,
                        image_bytes=captured[0],
                        image_mime=captured[1],
                        nvidia_model=nvidia_model,
                    )
                else:
                    response = ask_ai(
                        text,
                        provider,
                        history=previous_history,
                        context=ai_context,
                        nvidia_model=nvidia_model,
                    )
                response = tool_registry.execute_response_action(response or "")
            if not response:
                response = "I didn't get a usable response. Try that once more."
    except Exception as error:
        print(f"[ULTRON] Request failed ({type(error).__name__}): {error}")
        response = (
            f"I couldn't complete that request ({type(error).__name__}: {error})."
        )

    conversation_manager.add_assistant_message(response)
    return response


def _is_compound_request(text: str) -> bool:
    # Native handlers intentionally execute only one complete command.
    # Let the AI parse joined requests so no question/action is silently dropped.
    return bool(re.search(r"\b(?:and then|and also|also|then|and)\b", text, re.I))
