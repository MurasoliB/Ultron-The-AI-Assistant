import base64
import re
import threading
from typing import Optional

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


def _handle_cerebro_nl_command(text: str, private_mode: bool = False) -> Optional[str]:
    q = (text or "").strip().lower()
    if not q or private_mode:
        if private_mode and ("what do you know about me" in q or "career goals" in q):
            return "Private mode is active for this conversation — personal Cerebro memory retrieval and storage are disabled."
        return None
    try:
        from cloud_memory import cerebro
    except Exception:
        return None

    if re.search(r"\b(?:what do you know about me|what do you remember about me)\b", q):
        prof = cerebro.get_profile()
        mems = cerebro.list_all(limit=40, include_sensitive=False)
        projs = cerebro.list_projects()
        goals = cerebro.list_goals()
        if not prof and not mems and not projs and not goals:
            return "I don't have confirmed personal memories stored yet. Would you like to share or import your Creator Profile in the Cerebro 3.0 dashboard?"

        sections: list[str] = ["## 🧠 Creator Dossier"]
        if prof and prof.get("confirmed"):
            sections.append(
                f"| Field | Details |\n| :--- | :--- |\n"
                f"| **Name** | {prof.get('name') or 'Creator'} |\n"
                f"| **Location** | {prof.get('native_place') or 'Unset'} |"
            )
            career = prof.get("career") or {}
            if isinstance(career, dict) and (career.get("target_role") or career.get("salary_ambition")):
                sections.append(
                    f"## 🎯 Career Ambition\n"
                    f"- (goal) **Target Role:** {career.get('target_role') or 'Not set'}\n"
                    f"- (goal) **Compensation Goal:** {career.get('salary_ambition') or 'Not set'}"
                )

        groups: dict[str, list[str]] = {}
        for m in mems:
            lyr = (m.get("layer") or "semantic").lower()
            groups.setdefault(lyr, []).append(m["content"])

        layer_titles = [
            ("identity", "## 🪪 Identity & Core Facts"),
            ("goal", "## 🚀 Goals & Learning"),
            ("procedural", "## ⚙️ Preferences & Style"),
            ("semantic", "## 📚 Academic & Knowledge Base"),
            ("episodic", "## 🏆 Certificates & Milestones"),
            ("project", "## 🛠️ Projects"),
            ("temporal", "## ⏳ Recent Updates"),
        ]
        for key, heading in layer_titles:
            items = groups.get(key) or []
            if items:
                sections.append(heading + "\n" + "\n".join(f"- ({key}) {it}" for it in items[:8]))

        if projs:
            p_names = ", ".join(p["name"] for p in projs[:12])
            sections.append(f"## 💻 Tracked Projects ({len(projs)})\n- (project) {p_names}")
        return "\n\n".join(sections)

    if re.search(r"\b(?:my current career goals|my career goals|what are my goals)\b", q):
        goals = cerebro.list_goals()
        mems = cerebro.recall("career goal ambition", top_k=5, layer="goal")
        lines = []
        for g in goals:
            lines.append(f"- **{g['title']}** ({g['horizon']}, {g['status']})")
        for m in mems:
            lines.append(f"- {m['content']}")
        if not lines:
            return "No career goals are stored in Cerebro yet. Would you like me to save your career goals?"
        return "**Your Current Career Goals:**\n" + "\n".join(lines)

    if re.search(r"\b(?:remember about my projects|show.*my projects)\b", q):
        projs = cerebro.list_projects()
        mems = cerebro.recall("project", top_k=6, layer="project")
        lines = [f"- **{p['name']}** ({p['status']})" for p in projs] + [f"- {m['content']}" for m in mems]
        if not lines:
            return "No project memories are stored yet. Tell me about a project or import your profile in Cerebro 2.0."
        return "**Stored Project Intelligence:**\n" + "\n".join(lines)

    if re.search(r"\b(?:show my personal timeline|personal timeline)\b", q):
        mems = cerebro.list_all(limit=15, status="all", include_sensitive=False)
        if not mems:
            return "Your personal timeline is currently empty."
        lines = [f"- [{m['status']}] ({m['layer']}) {m['content']}" for m in mems]
        return "**Personal Memory Timeline:**\n" + "\n".join(lines)

    if re.search(r"\bexport my memories\b", q):
        stats = cerebro.get_statistics()
        return f"Cerebro holds **{stats['total_memories']}** active memories, **{stats['documents']}** documents, and **{stats['relationships']}** graph links. Use **Cerebro 2.0 → Settings → Export JSON** (or `GET /api/cerebro/export`) to download your encrypted backup."

    if re.search(r"\bdisable memory for this conversation\b", q):
        return "To disable memory for this conversation, click the **Private Mode** toggle in the topbar (or send `private_mode: true`)."

    # Local-only Sensitive Vault lookup (NEVER sent to Gemini/Groq/NVIDIA)
    if re.search(r"\b(?:aadha?ar|apaar|appar|pan\s*card|passport|voter\s*id|driving\s*licen[cs]e|sensitive\s*notes?|my\s*vault|show\s*vault)\b", q):
        sens_hits = cerebro.recall(text, top_k=5, layer="sensitive", include_sensitive=True)
        if not sens_hits:
            sens_hits = cerebro.list_all(limit=10, layer="sensitive", include_sensitive=True)
        if not sens_hits:
            return (
                "No matching entry found in your local **Sensitive Vault** yet. "
                "Add it in **Cerebro 3.0 → Memories & Approvals** with layer set to **`sensitive`**. "
                "(It stays local-only and is never sent to external AI APIs.)"
            )
        lines = [f"- {h['content']}" for h in sens_hits]
        return "**🔒 Local Sensitive Vault (not sent to external AI):**\n" + "\n".join(lines)

    return None


def process_message(
    message: str,
    provider: str = "auto",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
    nvidia_model: str = None,
    private_mode: bool = False,
) -> str:
    with _request_lock:
        return _process_message(
            message,
            provider,
            image_bytes=image_bytes,
            image_mime=image_mime,
            nvidia_model=nvidia_model,
            private_mode=private_mode,
        )


def _process_message(
    message: str,
    provider: str,
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
    nvidia_model: str = None,
    private_mode: bool = False,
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
        elif remember_match and not private_mode:
            fact = remember_match.group(1).strip().rstrip(".!?")
            remember_fact(fact)
            try:
                from cloud_memory import cerebro
                cerebro.add_memory(fact, category="semantic", source_type="explicit_remember")
            except Exception as mem_err:
                response = f"Couldn't store that in Cerebro: {mem_err}"
            else:
                response = "Noted. I’ll remember that in Cerebro."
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
            nl_mem_reply = _handle_cerebro_nl_command(text, private_mode=private_mode)
            if nl_mem_reply is not None:
                response = nl_mem_reply
            elif not _is_compound_request(text):
                response = tool_registry.execute_response_action(text, context=context) if False else tool_registry.execute_native_command(text, context=context)
            if not response:
                ai_context = context
                rag_meta = {"used_count": 0, "sources": [], "private_mode": private_mode}
                try:
                    from cloud_memory import cerebro
                    rag_meta = cerebro.build_rag_context(text, private_mode=private_mode)
                    mem_ctx = rag_meta.get("context_text", "")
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
                response = tool_registry.execute_response_action(
                    response or "",
                    user_text=text,
                    has_uploaded_image=bool(image_bytes),
                )
                # If a rogue GUI action tag was stripped leaving no text (e.g. Q&A screenshot), re-ask text-only!
                if not (response or "").strip() and image_bytes:
                    response = ask_ai(
                        f"{text}\n\n[IMPORTANT: Do NOT output any [[ACTION:...]] tags or click anything. Read the image and answer the user's question directly with clean text/code.]",
                        provider,
                        history=previous_history,
                        context=ai_context,
                        image_bytes=image_bytes,
                        image_mime=image_mime,
                        nvidia_model=nvidia_model,
                    )
                    response = re.sub(r"\[\[ACTION:[^\]]*\]\]", "", response or "").strip()
                try:
                    from cloud_memory import cerebro
                    ext = cerebro.process_turn_extraction(text, response or "", private_mode=private_mode)
                    pending_cnt = len(ext.get("pending") or [])
                    cerebro_state = (
                        "PRIVATE MODE ACTIVE" if private_mode
                        else ("MEMORY APPROVAL REQUIRED" if pending_cnt > 0
                              else ("RELEVANT CONTEXT RETRIEVED" if rag_meta.get("used_count", 0) > 0 else "CEREBRO ONLINE"))
                    )
                    _set_last_generated_media(
                        memory_used_count=rag_meta.get("used_count", 0),
                        memory_sources=rag_meta.get("sources", []),
                        cerebro_state=cerebro_state,
                        pending_approvals_added=pending_cnt,
                    )
                except Exception:
                    pass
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
