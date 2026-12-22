import os
import re
import requests
from dotenv import load_dotenv
from groq import Groq
from google import genai
from google.genai import types
import config

load_dotenv()

# 1. Initialize Groq
groq_api_key = os.getenv("GROQ_API_KEY")
groq_client = None
if groq_api_key:
    groq_client = Groq(api_key=groq_api_key)

# 2. Initialize Gemini
gemini_api_key = os.getenv("GEMINI_API_KEY")
gemini_client = None
if gemini_api_key:
    gemini_client = genai.Client(api_key=gemini_api_key)

# 3. Initialize NVIDIA NIM
nvidia_api_key = config.NVIDIA_API_KEY
NVIDIA_API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_MODEL = os.getenv("NVIDIA_MODEL", "qwen/qwen4-35b-a3b").strip()

# Candidate Gemini fallback models (all support multimodal Vision + text)
GEMINI_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-2.5-flash",
    "gemini-flash-latest",
]

GROQ_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]


def _build_chat_messages(message: str, history=None, context: str = "") -> list[dict]:
    messages = [{"role": "system", "content": config.SYSTEM_PROMPT}]
    if context:
        messages.append({
            "role": "system",
            "content": f"Relevant conversation and memory context:\n{context}",
        })
    for item in history or []:
        if item.get("role") in ("user", "assistant") and item.get("content"):
            messages.append({
                "role": item["role"],
                "content": item["content"],
            })
    messages.append({"role": "user", "content": message})
    return messages


def _is_code_request(message: str) -> bool:
    """Check if the user request involves code generation, scripting, or technical detail."""
    if not message:
        return False
    m = message.lower()
    if "```" in message:
        return True

    code_terms = [
        "code", "program", "script", "python", "java", "javascript", "js", "ts",
        "typescript", "c++", "cpp", "c#", "csharp", "rust", "golang", "go",
        "html", "css", "sql", "php", "ruby", "swift", "kotlin", "dart",
        "react", "vue", "angular", "node", "express", "flask", "django", "fastapi",
        "spring", "flutter", "function", "class", "algorithm", "method", "loop",
        "array", "object", "develop", "build", "create", "implement", "generate",
        "write a", "write me", "app", "application", "website", "webpage",
        "component", "file", "api", "backend", "frontend", "database", "query",
        "regex", "bug", "debug", "refactor", "unit test", "test case", "docker",
        "yaml", "json", "xml", "syntax", "compiler", "terminal", "powershell",
        "bash", "shell", "git", "solve", "calculator"
    ]
    for term in code_terms:
        if re.search(rf"\b{re.escape(term)}\b", m):
            return True
    return False


def ask_groq(message: str, history=None, context: str = "") -> str:
    """Query lightning-fast Groq LPU engine with expanded token allowance and auto-continuation."""
    if not groq_client:
        raise ValueError("Groq client not initialized.")

    messages = _build_chat_messages(message, history=history, context=context)

    code_request = _is_code_request(message)
    # Increased token limits: 16,384 tokens for code/technical requests, 4,096 for general conversation
    max_toks = 16384 if code_request else 4096
    temperature = 0.2 if code_request else 0.7

    last_err = None
    for m in GROQ_MODELS:
        try:
            full_content = ""
            current_messages = list(messages)

            # Auto-continue if the model stops before finishing the code
            for _ in range(4):
                response = groq_client.chat.completions.create(
                    model=m,
                    messages=current_messages,
                    max_tokens=max_toks,
                    temperature=temperature
                )
                choice = response.choices[0]
                chunk = choice.message.content or ""
                finish_reason = choice.finish_reason

                full_content += chunk

                # If the generation finished completely and code blocks are balanced, we are done
                if finish_reason != "length" and full_content.count("```") % 2 == 0:
                    break

                # If truncated mid-response or open code block remains, request continuation
                current_messages.append({"role": "assistant", "content": chunk})
                current_messages.append({
                    "role": "user",
                    "content": "Continue generating the rest of the code directly from where you stopped. Do not repeat code already output, continue seamlessly until finished."
                })

            # Ensure all code blocks are properly closed
            if full_content.count("```") % 2 != 0:
                full_content += "\n```"

            return full_content.strip()
        except Exception as err:
            last_err = err
            continue

    raise last_err if last_err else RuntimeError("All Groq models failed.")


def ask_nvidia(
    message: str,
    history=None,
    context: str = "",
    model: str = None,
) -> str:
    """Query NVIDIA NIM's OpenAI-compatible chat-completions endpoint."""
    if not nvidia_api_key:
        raise ValueError("NVIDIA_API_KEY is not configured.")
    selected_model = (model or NVIDIA_MODEL).strip()
    if not selected_model:
        raise ValueError("NVIDIA_MODEL must be set to a model available to your NVIDIA API key.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", selected_model):
        raise ValueError("Invalid NVIDIA model ID.")

    messages = _build_chat_messages(message, history=history, context=context)
    code_request = _is_code_request(message)
    max_toks = 8192 if code_request else 4096
    temperature = 0.2 if code_request else 0.7
    full_content = ""
    current_messages = list(messages)

    for _ in range(4):
        response = requests.post(
            NVIDIA_API_URL,
            headers={
                "Authorization": f"Bearer {nvidia_api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={
                "model": selected_model,
                "messages": current_messages,
                "max_tokens": max_toks,
                "temperature": temperature,
                "stream": False,
            },
            timeout=120,
        )
        if response.status_code == 202:
            raise RuntimeError(
                "NVIDIA accepted the request for asynchronous processing; "
                "this client currently expects a completed chat response."
            )
        response.raise_for_status()
        payload = response.json()
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise RuntimeError("NVIDIA returned a chat response without completion choices.")

        choice = choices[0]
        message_data = choice.get("message") or {}
        chunk = message_data.get("content") or ""
        if not isinstance(chunk, str):
            raise RuntimeError("NVIDIA returned a non-text chat completion.")
        full_content += chunk
        if choice.get("finish_reason") != "length" and full_content.count("```") % 2 == 0:
            break

        current_messages.append({"role": "assistant", "content": chunk})
        current_messages.append({
            "role": "user",
            "content": (
                "Continue generating the rest of the response directly from where you stopped. "
                "Do not repeat content already output; continue seamlessly until finished."
            ),
        })

    if full_content.count("```") % 2 != 0:
        full_content += "\n```"
    return full_content.strip()


def ask_gemini(
    message: str,
    history=None,
    context: str = "",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
) -> str:
    """Query the fast Gemini Flash model with expanded token allowance and optional vision input."""
    if not gemini_client:
        raise ValueError("Gemini client not initialized.")

    transcript = "\n".join(
        f"{'User' if item.get('role') == 'user' else 'Ultron'}: "
        f"{item.get('content', '')}"
        for item in history or []
        if item.get("role") in ("user", "assistant") and item.get("content")
    )
    context_block = (
        f"\n\nRelevant conversation and memory context:\n{context}"
        if context else ""
    )
    vision_note = (
        "\n\n[LIVE SCREEN IMAGE ATTACHED: The attached image is a real-time capture of Murasoli's entire laptop screen right now. "
        "Examine every visible window, code editor, terminal output, error message, browser tab, UI element, and text directly from the image alongside the live window context.]"
        if image_bytes else ""
    )
    history_block = f"\n\nRecent conversation:\n{transcript}" if transcript else ""
    full_prompt = (
        f"{config.SYSTEM_PROMPT}{context_block}{vision_note}{history_block}"
        f"\n\nUser: {message}\nUltron:"
    )
    last_err = None

    code_request = _is_code_request(message)
    # Increased token limits: 8,192 tokens for code/technical requests, 4,096 for general conversation
    max_toks = 8192 if code_request else 4096
    temperature = 0.2 if code_request else 0.7

    for m in GEMINI_MODELS:
        try:
            full_content = ""
            current_prompt = full_prompt
            image_part = (
                types.Part.from_bytes(data=image_bytes, mime_type=image_mime)
                if image_bytes else None
            )

            for step in range(4):
                contents_payload = (
                    [image_part, current_prompt]
                    if (image_part is not None and step == 0)
                    else current_prompt
                )
                response = gemini_client.models.generate_content(
                    model=m,
                    contents=contents_payload,
                    config={
                        "max_output_tokens": max_toks,
                        "temperature": temperature,
                    }
                )
                chunk = response.text or ""
                full_content += chunk

                is_truncated = False
                candidates = getattr(response, "candidates", None)
                if isinstance(candidates, (list, tuple)) and candidates:
                    fr = str(getattr(candidates[0], "finish_reason", "")).upper()
                    if "MAX_TOKENS" in fr or "LENGTH" in fr:
                        is_truncated = True

                if not is_truncated and full_content.count("```") % 2 == 0:
                    break

                current_prompt += f"{chunk}\n\n[System: Continue generating the rest of the code directly from where you stopped. Do not repeat code already written, continue until finished.]\nUltron:"

            if full_content.count("```") % 2 != 0:
                full_content += "\n```"

            return full_content.strip()
        except Exception as e:
            last_err = e
            continue

    raise last_err if last_err else RuntimeError("All Gemini models failed.")


def _enrich_context_with_ocr(context: str, image_bytes: bytes) -> str:
    """Extract on-screen text locally via Windows OCR when falling back to text-only LLMs."""
    try:
        from screen_vision import extract_screen_text_ocr
        ocr_text = extract_screen_text_ocr(image_bytes)
        if ocr_text:
            block = f"[ON-SCREEN OCR TEXT]\n{ocr_text}"
            return f"{context}\n\n{block}" if context else block
    except Exception:
        pass
    return context


def ask_ai(
    message: str,
    provider: str = "auto",
    history=None,
    context: str = "",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
    nvidia_model: str = None,
) -> str:
    """
    Query the selected provider.
    - When image_bytes is attached, Gemini Vision is prioritized (with local OCR + Groq fallback).
    - For text-only requests in auto mode, Groq runs first and falls back to Gemini.
    """
    provider = provider.lower().strip()
    def ask_with_context(function, extra_context=context, **kwargs):
        if history is None and not extra_context and not kwargs:
            return function(message)
        return function(message, history=history, context=extra_context, **kwargs)

    def ask_nvidia_with_selection():
        kwargs = {"model": nvidia_model} if nvidia_model else {}
        return ask_with_context(ask_nvidia, **kwargs)

    if provider == "groq":
        if image_bytes:
            ocr_ctx = _enrich_context_with_ocr(context, image_bytes)
            return ask_with_context(ask_groq, extra_context=ocr_ctx)
        return ask_with_context(ask_groq)
    if provider in ["gemini", "geminai"]:
        if image_bytes:
            return ask_gemini(
                message,
                history=history,
                context=context,
                image_bytes=image_bytes,
                image_mime=image_mime,
            )
        return ask_with_context(ask_gemini)
    if provider == "nvidia":
        if image_bytes:
            raise ValueError(
                "The configured NVIDIA provider is text-only; select Gemini for image input."
            )
        return ask_nvidia_with_selection()
    if provider not in ["", "auto"]:
        raise ValueError(f"Unknown AI provider: {provider}")

    # Vision priority path when a live screen capture is attached
    if image_bytes:
        if gemini_client:
            try:
                return ask_gemini(
                    message,
                    history=history,
                    context=context,
                    image_bytes=image_bytes,
                    image_mime=image_mime,
                )
            except Exception as gemini_err:
                print(f"WARN [Brain]: Gemini Vision failed ({gemini_err}). Falling back to OCR + Groq...")
        if groq_client:
            ocr_ctx = _enrich_context_with_ocr(context, image_bytes)
            return ask_with_context(ask_groq, extra_context=ocr_ctx)
        raise RuntimeError("No AI engine reachable for screen vision analysis.")

    # 1. Primary (Text): Groq
    if groq_client:
        try:
            return ask_with_context(ask_groq)
        except Exception as groq_err:
            print(f"WARN [Brain]: Groq request failed ({groq_err}). Falling back to Gemini...")

    # 2. Secondary / Fallback: Gemini
    if gemini_client:
        try:
            return ask_with_context(ask_gemini)
        except Exception as gemini_err:
            print(f"ERROR [Brain]: Gemini also failed ({gemini_err}).")
            if not nvidia_api_key:
                raise gemini_err

    # 3. Optional text fallback: NVIDIA NIM
    if nvidia_api_key:
        try:
            return ask_nvidia_with_selection()
        except Exception as nvidia_err:
            print(f"ERROR [Brain]: NVIDIA also failed ({nvidia_err}).")
            raise nvidia_err

    raise RuntimeError(
        "No AI engine (Groq, Gemini, or NVIDIA) is currently configured or reachable."
    )
