import asyncio
import base64
import io
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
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
NVIDIA_TIMEOUT_SECONDS = float(os.getenv("NVIDIA_TIMEOUT_SECONDS", "60") or 60)
NVIDIA_FALLBACK_MODELS = [
    "meta/llama-3.3-70b-instruct",
    "qwen/qwen2.5-coder-32b-instruct",
    "mistralai/mistral-large-2-instruct",
]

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

_KEY_COOLDOWN_LOCK = threading.Lock()
_key_cooldowns: dict[str, float] = {}


def _get_provider_keys(provider: str) -> list[str]:
    """Return configured API keys for a provider, prioritizing non-cooled-down keys."""
    p = (provider or "").strip().lower()
    raw_keys: list[str] = []

    if p == "nvidia":
        if nvidia_api_key:
            raw_keys.append(str(nvidia_api_key).strip())
        env_prefix = "NVIDIA"
    elif p == "groq":
        if groq_api_key:
            raw_keys.append(str(groq_api_key).strip())
        env_prefix = "GROQ"
    elif p in ("gemini", "geminai"):
        if gemini_api_key:
            raw_keys.append(str(gemini_api_key).strip())
        env_prefix = "GEMINI"
    else:
        return []

    env_candidates = [os.getenv(f"{env_prefix}_API_KEY")]
    for idx in range(1, 6):
        env_candidates.append(os.getenv(f"{env_prefix}_API_KEY_{idx}"))
    multi = os.getenv(f"{env_prefix}_API_KEYS") or ""
    env_candidates.extend(part.strip() for part in multi.split(",") if part.strip())

    for candidate in env_candidates:
        val = (candidate or "").strip()
        if val and val not in raw_keys:
            raw_keys.append(val)

    now = time.monotonic()
    with _KEY_COOLDOWN_LOCK:
        ready = [k for k in raw_keys if _key_cooldowns.get(f"{p}:{k}", 0.0) <= now]
        cooling = [k for k in raw_keys if _key_cooldowns.get(f"{p}:{k}", 0.0) > now]
    return ready + cooling


def _mark_key_cooldown(provider: str, key: str, seconds: float = 60.0) -> None:
    if not key:
        return
    with _KEY_COOLDOWN_LOCK:
        _key_cooldowns[f"{provider}:{key}"] = time.monotonic() + seconds


def _is_retryable_error(err: Exception) -> bool:
    """Detect rate-limit (429), quota exhaustion, timeout, or transient upstream errors."""
    msg = str(err).lower()
    markers = (
        "429",
        "rate limit",
        "rate_limit",
        "too many requests",
        "quota",
        "resource_exhausted",
        "exceeded",
        "timeout",
        "timed out",
        "502",
        "503",
        "504",
        "overloaded",
        "capacity",
        "connection",
    )
    return any(m in msg for m in markers)


def _extract_nvidia_error_detail(response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict):
            if isinstance(data.get("detail"), str):
                return data["detail"]
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(data.get("message"), str):
                return data["message"]
    except Exception:
        pass
    text = getattr(response, "text", "") or ""
    return text[:300].strip() or f"HTTP {getattr(response, 'status_code', 'error')}"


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


def _run_groq_with_client(client, messages: list[dict], max_toks: int, temperature: float) -> str:
    last_err = None
    for m in GROQ_MODELS:
        tok_candidates = [max_toks]
        for fallback_tok in (16384, 8192):
            if fallback_tok < max_toks:
                tok_candidates.append(fallback_tok)
        for cur_max_toks in tok_candidates:
            try:
                full_content = ""
                current_messages = list(messages)

                for _ in range(6):
                    response = client.chat.completions.create(
                        model=m,
                        messages=current_messages,
                        max_tokens=cur_max_toks,
                        temperature=temperature,
                    )
                    choice = response.choices[0]
                    chunk = choice.message.content or ""
                    finish_reason = choice.finish_reason

                    full_content += chunk

                    if finish_reason != "length" and full_content.count("```") % 2 == 0:
                        break

                    current_messages.append({"role": "assistant", "content": chunk})
                    current_messages.append({
                        "role": "user",
                        "content": "Continue generating the rest of the code directly from where you stopped. Do not repeat code already output, continue seamlessly until finished."
                    })

                if full_content.count("```") % 2 != 0:
                    full_content += "\n```"

                return full_content.strip()
            except Exception as err:
                last_err = err
                err_l = str(err).lower()
                if "max_tokens" in err_l or "max completion" in err_l or "400" in err_l:
                    continue
                break

    raise last_err if last_err else RuntimeError("All Groq models failed.")


def ask_groq(message: str, history=None, context: str = "") -> str:
    """Query lightning-fast Groq LPU engine with expanded token allowance and key rotation."""
    extra_keys = _get_provider_keys("groq")
    if not groq_client and not extra_keys:
        raise ValueError("Groq client not initialized.")

    messages = _build_chat_messages(message, history=history, context=context)
    code_request = _is_code_request(message)
    max_toks = 32768 if code_request else 4096
    temperature = 0.2 if code_request else 0.7

    clients_to_try: list[tuple[str, object]] = []
    if groq_client is not None:
        clients_to_try.append((str(groq_api_key or ""), groq_client))
    for key in extra_keys:
        if key != (groq_api_key or "") or groq_client is None:
            clients_to_try.append((key, Groq(api_key=key)))

    last_err = None
    for key, client in clients_to_try:
        try:
            return _run_groq_with_client(client, messages, max_toks, temperature)
        except Exception as err:
            last_err = err
            if key and _is_retryable_error(err):
                _mark_key_cooldown("groq", key)
            continue

    raise last_err if last_err else RuntimeError("All Groq keys and models failed.")


def ask_nvidia(
    message: str,
    history=None,
    context: str = "",
    model: str = None,
) -> str:
    """Query NVIDIA NIM's OpenAI-compatible chat-completions endpoint with key/model fallback."""
    keys = _get_provider_keys("nvidia")
    if not keys:
        raise ValueError("NVIDIA_API_KEY is not configured.")

    selected_model = (model or NVIDIA_MODEL).strip()
    if not selected_model:
        raise ValueError("NVIDIA_MODEL must be set to a model available to your NVIDIA API key.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", selected_model):
        raise ValueError("Invalid NVIDIA model ID.")

    messages = _build_chat_messages(message, history=history, context=context)
    code_request = _is_code_request(message)
    initial_max_toks = 16384 if code_request else 4096
    temperature = 0.2 if code_request else 0.7

    candidate_models = [selected_model] + [
        m for m in NVIDIA_FALLBACK_MODELS if m != selected_model
    ]

    last_err = None
    for key in keys:
        for candidate_model in candidate_models:
            max_toks = initial_max_toks
            full_content = ""
            current_messages = list(messages)
            try:
                for _ in range(6):
                    try:
                        response = requests.post(
                            NVIDIA_API_URL,
                            headers={
                                "Authorization": f"Bearer {key}",
                                "Accept": "application/json",
                                "Content-Type": "application/json",
                            },
                            json={
                                "model": candidate_model,
                                "messages": current_messages,
                                "max_tokens": max_toks,
                                "temperature": temperature,
                                "stream": False,
                            },
                            timeout=NVIDIA_TIMEOUT_SECONDS,
                        )
                    except requests.RequestException as req_err:
                        raise RuntimeError(f"NVIDIA request failed: {req_err}") from req_err

                    if response.status_code == 202:
                        raise RuntimeError(
                            "NVIDIA accepted the request for asynchronous processing; "
                            "this client currently expects a completed chat response."
                        )

                    if response.status_code == 400 and max_toks > 4096:
                        max_toks = 4096
                        response = requests.post(
                            NVIDIA_API_URL,
                            headers={
                                "Authorization": f"Bearer {key}",
                                "Accept": "application/json",
                                "Content-Type": "application/json",
                            },
                            json={
                                "model": candidate_model,
                                "messages": current_messages,
                                "max_tokens": max_toks,
                                "temperature": temperature,
                                "stream": False,
                            },
                            timeout=NVIDIA_TIMEOUT_SECONDS,
                        )

                    try:
                        response.raise_for_status()
                    except requests.HTTPError as http_err:
                        detail = _extract_nvidia_error_detail(response)
                        status = getattr(response, "status_code", "HTTP")
                        raise RuntimeError(f"NVIDIA NIM {status} ({candidate_model}): {detail}") from http_err

                    payload = response.json()
                    choices = payload.get("choices") if isinstance(payload, dict) else None
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        raise RuntimeError("NVIDIA returned a chat response without completion choices.")

                    choice = choices[0]
                    message_data = choice.get("message") or {}
                    chunk = message_data.get("content")
                    if chunk is None and message_data.get("reasoning_content"):
                        chunk = message_data.get("reasoning_content")
                    if chunk is None:
                        chunk = ""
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
                cleaned = re.sub(r"<think>.*?</think>", "", full_content, flags=re.DOTALL).strip()
                if cleaned:
                    return cleaned
                if full_content.strip():
                    return full_content.strip()
                raise RuntimeError(f"NVIDIA NIM returned an empty response for {candidate_model}.")
            except Exception as err:
                last_err = err
                err_text = str(err).lower()
                if _is_retryable_error(err) or "401" in err_text or "403" in err_text:
                    _mark_key_cooldown("nvidia", key)
                    break  # Rotate to next NVIDIA API key
                continue  # Try next fallback NVIDIA model

    raise last_err if last_err else RuntimeError("All NVIDIA NIM models failed.")


def _run_gemini_with_client(
    client,
    message: str,
    history=None,
    context: str = "",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
) -> str:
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
        "Examine every visible window, code editor, terminal output, error message, browser tab, UI element, and text directly from the image alongside the live window context. "
        "VISUAL-TRUTH DIRECTIVE: Objectively identify the actual subject, text, characters, or objects visible in the image FIRST. "
        "Never blindly accept or play along with a conflicting user label or false premise; if the user misidentifies what is shown, politely but firmly correct them based on what is actually in the image.]"
        if image_bytes else ""
    )
    history_block = f"\n\nRecent conversation:\n{transcript}" if transcript else ""
    full_prompt = (
        f"{config.SYSTEM_PROMPT}{context_block}{vision_note}{history_block}"
        f"\n\nUser: {message}\nUltron:"
    )
    last_err = None

    code_request = _is_code_request(message)
    max_toks = 16384 if code_request else 4096
    temperature = 0.2 if code_request else 0.7

    for m in GEMINI_MODELS:
        try:
            full_content = ""
            current_prompt = full_prompt
            image_part = (
                types.Part.from_bytes(data=image_bytes, mime_type=image_mime)
                if image_bytes else None
            )

            for step in range(6):
                contents_payload = (
                    [image_part, current_prompt]
                    if (image_part is not None and step == 0)
                    else current_prompt
                )
                response = client.models.generate_content(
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


def ask_gemini(
    message: str,
    history=None,
    context: str = "",
    image_bytes: bytes = None,
    image_mime: str = "image/jpeg",
) -> str:
    """Query Gemini Flash models with multi-key rotation and optional vision input."""
    extra_keys = _get_provider_keys("gemini")
    if not gemini_client and not extra_keys:
        raise ValueError("Gemini client not initialized.")

    clients_to_try: list[tuple[str, object]] = []
    if gemini_client is not None:
        clients_to_try.append((str(gemini_api_key or ""), gemini_client))
    for key in extra_keys:
        if key != (gemini_api_key or "") or gemini_client is None:
            clients_to_try.append((key, genai.Client(api_key=key)))

    last_err = None
    for key, client in clients_to_try:
        try:
            return _run_gemini_with_client(
                client,
                message,
                history=history,
                context=context,
                image_bytes=image_bytes,
                image_mime=image_mime,
            )
        except Exception as err:
            last_err = err
            if key and _is_retryable_error(err):
                _mark_key_cooldown("gemini", key)
            continue

    raise last_err if last_err else RuntimeError("All Gemini keys and models failed.")


def _should_web_research(query: str) -> bool:
    """Return True for factual, research, deep-learn, or verification queries."""
    q = (query or "").strip().lower()
    if len(q) < 6 or "[ultron code studio" in q:
        return False
    skip_prefixes = (
        "hi", "hello", "hey", "good morning", "good evening", "good night",
        "thanks", "thank you", "bye", "open ", "close ", "play ", "pause",
        "volume ", "mute", "unmute", "screenshot", "lock ", "shutdown", "restart",
        "create ", "build ", "generate ", "make ", "draw ", "write code",
    )
    if any(q == p.strip() or q.startswith(p) for p in skip_prefixes):
        return False
    research_markers = (
        "?", "who ", "what ", "when ", "where ", "why ", "how ",
        "is it true", "fact check", "verify", "research", "deep learn",
        "explain", "define", "history of", "latest", "news", "current",
        "tell me about", "compare", "difference between",
    )
    return any(marker in q for marker in research_markers)


def _quick_web_research(query: str, timeout: float = 2.5) -> str:
    """Fast, lightweight web research helper with DuckDuckGo and Wikipedia fallbacks."""
    q = (query or "").strip()
    if not q:
        return ""
    snippets: list[str] = []

    # 1. Try ddgs / duckduckgo_search if installed
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with DDGS(timeout=timeout) as ddgs:
            results = list(ddgs.text(q, max_results=3))
        for r in results[:3]:
            title = (r.get("title") or "").strip()
            body = (r.get("body") or r.get("snippet") or "").strip()
            if body:
                snippets.append(f"- {title}: {body}" if title else f"- {body}")
        if snippets:
            return "[WEB RESEARCH SNIPPETS]\n" + "\n".join(snippets)
    except Exception:
        pass

    # 2. DuckDuckGo Instant Answer JSON API fallback
    try:
        resp = requests.get(
            "https://api.duckduckgo.com/",
            params={"q": q, "format": "json", "no_html": 1, "skip_disambig": 1},
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            abstract = (data.get("AbstractText") or "").strip()
            if abstract:
                snippets.append(f"- {abstract}")
            for topic in (data.get("RelatedTopics") or [])[:2]:
                if isinstance(topic, dict) and topic.get("Text"):
                    snippets.append(f"- {topic['Text'].strip()}")
            if snippets:
                return "[WEB RESEARCH SNIPPETS]\n" + "\n".join(snippets)
    except Exception:
        pass

    # 3. Wikipedia REST summary fallback
    try:
        import urllib.parse
        topic_slug = urllib.parse.quote(q.strip("?!. ").replace(" ", "_"))
        wiki_resp = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{topic_slug}",
            headers={"User-Agent": "ULTRON-Assistant/1.0"},
            timeout=timeout,
        )
        if wiki_resp.status_code == 200:
            extract = (wiki_resp.json().get("extract") or "").strip()
            if extract:
                return f"[WEB RESEARCH SNIPPETS]\n- {extract}"
    except Exception:
        pass

    return ""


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


def ask_ollama(message: str, history=None, context: str = "", model: str = None) -> str:
    """Query the dedicated Hugging Face Ollama Space via OpenAI-compatible /v1/chat/completions."""
    base_url = (os.getenv("OLLAMA_SPACE_URL") or os.getenv("OLLAMA_BASE_URL") or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("OLLAMA_SPACE_URL is not configured.")
    api_key = (os.getenv("OLLAMA_API_KEY") or "").strip()
    selected_model = (model or os.getenv("OLLAMA_MODEL") or "qwen2.5:1.5b").strip()
    messages = _build_chat_messages(message, history=history, context=context)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    resp = requests.post(
        f"{base_url}/api/chat",
        headers=headers,
        json={"model": selected_model, "messages": messages, "stream": False},
        timeout=90,
    )
    resp.raise_for_status()
    data = resp.json()
    content = ((data.get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError(f"Ollama returned an empty response for {selected_model}.")
    return content


def _provider_available(name: str) -> bool:
    if name == "groq":
        return groq_client is not None or bool(_get_provider_keys("groq"))
    if name == "gemini":
        return gemini_client is not None or bool(_get_provider_keys("gemini"))
    if name == "nvidia":
        return bool(_get_provider_keys("nvidia"))
    if name == "ollama":
        return bool((os.getenv("OLLAMA_SPACE_URL") or os.getenv("OLLAMA_BASE_URL") or "").strip())
    return False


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
    Query the selected provider with automatic multi-provider fallback on rate limits,
    timeouts, quota exhaustion, or missing keys.
    """
    provider = (provider or "auto").lower().strip()

    def ask_with_context(function, extra_context=context, **kwargs):
        if history is None and not extra_context and not kwargs:
            return function(message)
        return function(message, history=history, context=extra_context, **kwargs)

    def ask_nvidia_with_selection():
        kwargs = {"model": nvidia_model} if nvidia_model else {}
        return ask_with_context(ask_nvidia, **kwargs)

    if provider == "nvidia" and image_bytes:
        raise ValueError(
            "The configured NVIDIA provider is text-only; select Gemini for image input."
        )

    if provider not in ["", "auto", "groq", "gemini", "geminai", "nvidia", "ollama"]:
        raise ValueError(f"Unknown AI provider: {provider}")

    # Vision priority path when a live screen capture or image is attached.
    # NEVER silently pass a blind photo to a text-only LLM (prevents hallucinating wrong people).
    if image_bytes:
        errors = []
        if _provider_available("gemini"):
            try:
                return ask_gemini(
                    message,
                    history=history,
                    context=context,
                    image_bytes=image_bytes,
                    image_mime=image_mime,
                )
            except Exception as err:
                print(f"WARN [Brain]: gemini vision failed ({err}).")
                errors.append(f"gemini: {err}")
        # Only fall back to text-only Groq if OCR actually extracted substantial text (>25 chars)
        if _provider_available("groq"):
            try:
                from screen_vision import extract_screen_text_ocr
                ocr_only = (extract_screen_text_ocr(image_bytes) or "").strip()
            except Exception:
                ocr_only = ""
            if len(ocr_only) > 25:
                try:
                    ocr_ctx = (
                        f"{context}\n\n[TEXT EXTRACTED VIA OCR — NO PIXELS AVAILABLE; "
                        f"DO NOT guess faces/people not named in text]:\n{ocr_only[:3500]}"
                    ).strip()
                    return ask_with_context(ask_groq, extra_context=ocr_ctx)
                except Exception as err:
                    errors.append(f"groq-ocr: {err}")
        raise RuntimeError(
            "Vision analysis requires Gemini (image pixels could not be processed). "
            + ("; ".join(errors) if errors else "GEMINI_API_KEY not configured or quota reached.")
        )

    if provider in ("geminai", "gemini"):
        order = ["gemini", "groq", "nvidia", "ollama"]
    elif provider == "groq":
        order = ["groq", "gemini", "nvidia", "ollama"]
    elif provider == "nvidia":
        order = ["nvidia", "groq", "gemini", "ollama"]
    elif provider == "ollama":
        order = ["ollama", "groq", "gemini", "nvidia"]
    else:
        order = ["groq", "gemini", "nvidia", "ollama"]

    errors: list[str] = []
    for pname in order:
        if not _provider_available(pname):
            if pname == provider:
                errors.append(f"{pname}: not configured")
            continue
        try:
            if pname == "groq":
                return ask_with_context(ask_groq)
            if pname == "gemini":
                return ask_with_context(ask_gemini)
            if pname == "ollama":
                return ask_with_context(ask_ollama)
            return ask_nvidia_with_selection()
        except Exception as err:
            print(f"WARN [Brain]: {pname} failed ({err}). Falling back...")
            errors.append(f"{pname}: {err}")

    if errors:
        raise RuntimeError("All configured AI providers failed: " + "; ".join(errors))
    raise RuntimeError(
        "No AI engine (Groq, Gemini, or NVIDIA) is currently configured or reachable."
    )


_IMG_PROVIDER_COOLDOWN: dict[str, float] = {}


def _img_on_cooldown(name: str) -> bool:
    return time.time() < _IMG_PROVIDER_COOLDOWN.get(name, 0.0)


def _set_img_cooldown(name: str, seconds: float = 1800.0) -> None:
    _IMG_PROVIDER_COOLDOWN[name] = time.time() + seconds


def _generate_image_gemini(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    keys = _get_provider_keys("gemini")
    clients: list[object] = []
    if gemini_client is not None:
        clients.append(gemini_client)
    for k in keys:
        if k != (gemini_api_key or "") or gemini_client is None:
            clients.append(genai.Client(api_key=k))
    if not clients:
        raise ValueError("Gemini client not initialized.")

    last_err = None
    for client in clients:
        # 1. Try Imagen
        for imagen_model in ("imagen-3.0-generate-002", "imagen-3.0-fast-generate-001"):
            try:
                res = client.models.generate_images(
                    model=imagen_model,
                    prompt=prompt,
                    config=types.GenerateImagesConfig(number_of_images=1),
                )
                imgs = getattr(res, "generated_images", None) or []
                if imgs and getattr(imgs[0], "image", None) and getattr(imgs[0].image, "image_bytes", None):
                    return imgs[0].image.image_bytes, "image/png"
            except Exception as err:
                last_err = err
                msg = str(err)
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "limit: 0" in msg:
                    _set_img_cooldown("gemini", 1800.0)
                    raise err

        # 2. Try Gemini native image generation
        for gm in ("gemini-2.0-flash-exp-image-generation", "gemini-2.5-flash-image"):
            try:
                res = client.models.generate_content(
                    model=gm,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
                )
                for cand in getattr(res, "candidates", None) or []:
                    content = getattr(cand, "content", None)
                    for part in getattr(content, "parts", None) or []:
                        inline = getattr(part, "inline_data", None)
                        if inline and getattr(inline, "data", None):
                            data = inline.data
                            if isinstance(data, str):
                                data = base64.b64decode(data)
                            return bytes(data), getattr(inline, "mime_type", None) or "image/png"
            except Exception as err:
                last_err = err
                msg = str(err)
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "limit: 0" in msg:
                    _set_img_cooldown("gemini", 1800.0)
                    raise err

    raise last_err if last_err else RuntimeError("Gemini image generation failed.")


def _generate_image_nvidia(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    keys = _get_provider_keys("nvidia")
    if not keys:
        raise ValueError("NVIDIA_API_KEY is not configured.")

    endpoints = [
        ("https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux.1-schnell", {"prompt": prompt, "width": width, "height": height, "steps": 4, "seed": 0}),
        ("https://ai.api.nvidia.com/v1/genai/stabilityai/stable-diffusion-3-medium", {"prompt": prompt, "cfg_scale": 5, "aspect_ratio": "1:1", "seed": 0, "steps": 24}),
    ]
    last_err = None
    for key in keys:
        for url, payload in endpoints:
            try:
                resp = requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=20,
                )
                resp.raise_for_status()
                data = resp.json()
                b64 = None
                if isinstance(data, dict):
                    if isinstance(data.get("image"), str):
                        b64 = data["image"]
                    elif isinstance(data.get("artifacts"), list) and data["artifacts"]:
                        b64 = data["artifacts"][0].get("base64")
                    elif isinstance(data.get("data"), list) and data["data"]:
                        b64 = data["data"][0].get("b64_json")
                if b64:
                    return base64.b64decode(b64), "image/png"
            except Exception as err:
                last_err = err
                continue
    raise last_err if last_err else RuntimeError("NVIDIA image generation failed.")


_IMAGE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:"
    r"generate|create|make|draw|render|paint|produce|show\s+me"
    r")\s+(?:an?\s+|the\s+)?"
    r"(?:image|picture|photo|photograph|illustration|artwork|visual|pic)"
    r"(?:\s+of)?\s+",
    re.IGNORECASE,
)


def _clean_image_prompt(prompt: str) -> str:
    cleaned = (prompt or "").strip()
    for _ in range(3):
        nxt = _IMAGE_PREFIX_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned or (prompt or "").strip()


def _snap_dim(val: int, lo: int = 512, hi: int = 1280) -> int:
    try:
        v = int(val)
    except Exception:
        v = 1024
    v = max(lo, min(v, hi))
    return (v // 8) * 8


def _z_image_resolution(width: int, height: int) -> str:
    if width > height * 1.3:
        return "1280x720 ( 16:9 )"
    if height > width * 1.3:
        return "720x1280 ( 9:16 )"
    if width > height * 1.1:
        return "1152x864 ( 4:3 )"
    if height > width * 1.1:
        return "864x1152 ( 3:4 )"
    return "1024x1024 ( 1:1 )"


def _extract_gradio_file_url(payload_obj: object, host: str) -> str:
    """Recursively find the first generated image file URL inside a Gradio SSE complete payload."""
    if isinstance(payload_obj, dict):
        u = payload_obj.get("url")
        if isinstance(u, str) and u.startswith("http"):
            return u
        p = payload_obj.get("path")
        if isinstance(p, str) and p.startswith("/"):
            return f"https://{host}/gradio_api/file={p}"
        for v in payload_obj.values():
            found = _extract_gradio_file_url(v, host)
            if found:
                return found
    elif isinstance(payload_obj, list):
        for item in payload_obj:
            found = _extract_gradio_file_url(item, host)
            if found:
                return found
    return ""


def _call_gradio_image_space(host: str, endpoint: str, data: list, timeout: float = 55.0) -> tuple[bytes, str]:
    """Call a public Hugging Face ZeroGPU Gradio Space over pure HTTP SSE (no watermark, no gradio_client needed)."""
    hf_token = (os.getenv("HF_TOKEN") or getattr(config, "HF_TOKEN", "") or "").strip()
    hdrs = {"Content-Type": "application/json"}
    if hf_token:
        hdrs["Authorization"] = f"Bearer {hf_token}"

    submit = requests.post(
        f"https://{host}/gradio_api/call{endpoint}",
        headers=hdrs,
        json={"data": data},
        timeout=15,
    )
    if submit.status_code in (401, 403) and "Authorization" in hdrs:
        hdrs.pop("Authorization", None)
        submit = requests.post(
            f"https://{host}/gradio_api/call{endpoint}",
            headers=hdrs,
            json={"data": data},
            timeout=15,
        )
    submit.raise_for_status()
    event_id = submit.json().get("event_id")
    if not event_id:
        raise RuntimeError(f"{host} did not return an event_id.")

    img_url = ""
    with requests.get(
        f"https://{host}/gradio_api/call{endpoint}/{event_id}",
        headers=hdrs,
        stream=True,
        timeout=timeout,
    ) as sr:
        sr.raise_for_status()
        ev_type = None
        for line in sr.iter_lines(decode_unicode=True):
            if not line:
                continue
            if line.startswith("event:"):
                ev_type = line[6:].strip()
            elif line.startswith("data:"):
                raw_data = line[5:].strip()
                if ev_type == "error":
                    low = raw_data.lower()
                    if "quota" in low or "zerogpu" in low or "exceeded" in low or "limit" in low:
                        _set_img_cooldown("zerogpu", 1800.0)
                    raise RuntimeError(f"{host} error: {raw_data[:200]}")
                if ev_type == "complete":
                    img_url = _extract_gradio_file_url(json.loads(raw_data), host)
                    break

    if not img_url:
        raise RuntimeError(f"{host} completed without returning an image URL.")

    img_resp = requests.get(img_url, headers={"Authorization": hdrs["Authorization"]} if "Authorization" in hdrs else {}, timeout=25)
    img_resp.raise_for_status()
    ctype = (img_resp.headers.get("Content-Type") or "image/webp").split(";")[0].strip()
    if not ctype.startswith("image/") or len(img_resp.content) < 500:
        raise RuntimeError(f"{host} returned invalid image ({ctype}, {len(img_resp.content)}B).")
    return img_resp.content, ctype


def _cf_aspect_dims(width: int, height: int) -> tuple[int, int]:
    """Snap requested dims to fast, crisp dimensions supported by Cloudflare FLUX.2 & Leonardo."""
    if width > height * 1.35:
        return 1024, 576
    if height > width * 1.35:
        return 576, 1024
    if width > height * 1.1:
        return 1024, 768
    if height > width * 1.1:
        return 768, 1024
    return 1024, 1024


def _decode_cf_image_response(resp: requests.Response) -> tuple[bytes, str]:
    ct = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
    if "json" in ct:
        data = resp.json()
        b64 = ((data.get("result") or {}).get("image") if isinstance(data, dict) else None) or ""
        if not b64:
            raise RuntimeError("Cloudflare Workers AI returned no image payload.")
        return base64.b64decode(b64), "image/jpeg"
    if ct.startswith("image/") and len(resp.content) > 500:
        return resp.content, ct
    raise RuntimeError(f"Cloudflare returned unexpected response ({ct}, {len(resp.content)}B).")


def _generate_image_cloudflare_model(prompt: str, model_id: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    account_id = (os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    api_token = (os.getenv("CLOUDFLARE_API_TOKEN") or "").strip()
    if not account_id or not api_token:
        raise ValueError("CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN not configured.")
    cw, ch = _cf_aspect_dims(width, height)
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model_id}"
    if "flux-2" in model_id:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_token}"},
            files={
                "prompt": (None, prompt),
                "width": (None, str(cw)),
                "height": (None, str(ch)),
            },
            timeout=50,
        )
    elif "flux-1-schnell" in model_id:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
            json={"prompt": prompt, "steps": 8},
            timeout=35,
        )
    else:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
            json={"prompt": prompt, "width": cw, "height": ch},
            timeout=40,
        )
    if resp.status_code == 429:
        _set_img_cooldown("cloudflare", 1800.0)
    resp.raise_for_status()
    return _decode_cf_image_response(resp)


def _generate_image_cloudflare(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    return _generate_image_cloudflare_model(prompt, "@cf/black-forest-labs/flux-1-schnell", width, height)


def _generate_image_flux_schnell(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    w, h = _snap_dim(width), _snap_dim(height)
    return _call_gradio_image_space(
        "black-forest-labs-flux-1-schnell.hf.space",
        "/infer",
        [prompt, 0, True, w, h, 4],
        timeout=55.0,
    )


def _generate_image_z_image(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    res_label = _z_image_resolution(width, height)
    return _call_gradio_image_space(
        "tongyi-mai-z-image-turbo.hf.space",
        "/generate",
        [prompt, res_label, 42, 8, 3.0, True, []],
        timeout=65.0,
    )


def _generate_image_hf(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    """Fallback HF ZeroGPU Space (FLUX.1-dev) — HF Router deprecated FLUX/SDXL with 410 Gone."""
    w, h = _snap_dim(width), _snap_dim(height)
    return _call_gradio_image_space(
        "black-forest-labs-flux-1-dev.hf.space",
        "/infer",
        [prompt, 0, True, w, h, 3.5, 24],
        timeout=75.0,
    )


def _generate_image_pollinations(prompt: str, width: int = 1024, height: int = 1024) -> tuple[bytes, str]:
    encoded = urllib.parse.quote(prompt, safe="")
    url = f"https://image.pollinations.ai/prompt/{encoded}?width={width}&height={height}&nologo=true"
    resp = requests.get(url, timeout=20)
    if resp.status_code in (402, 429):
        _set_img_cooldown("pollinations", 1800.0)
    resp.raise_for_status()
    ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
    if not ctype.startswith("image/") or len(resp.content) < 200:
        raise RuntimeError(f"Pollinations returned invalid image response ({ctype}).")
    return resp.content, ctype


def _generate_image_horde(prompt: str) -> tuple[bytes, str]:
    api_key = (os.getenv("HORDE_API_KEY") or "0000000000").strip()
    photoreal_models = [
        "AlbedoBase XL 3.1",
        "ICBINP - I Can't Believe It's Not Photography",
        "AbsoluteReality",
        "Realistic Vision",
        "Deliberate",
    ]
    submit = requests.post(
        "https://stablehorde.net/api/v2/generate/async",
        headers={"apikey": api_key, "Content-Type": "application/json"},
        json={
            "prompt": f"{prompt} ### blurry, distorted face, bad anatomy, watermark, text, logo, extra limbs",
            "models": photoreal_models,
            "params": {
                "width": 512,
                "height": 512,
                "steps": 18,
                "cfg_scale": 6.5,
                "sampler_name": "k_dpmpp_2m",
                "karras": True,
            },
            "r2": True,
            "nsfw": False,
            "censor_nsfw": True,
        },
        timeout=15,
    )
    submit.raise_for_status()
    job_id = submit.json().get("id")
    if not job_id:
        raise RuntimeError("AI Horde did not return a job ID.")

    deadline = time.time() + 75.0
    while time.time() < deadline:
        time.sleep(2.5)
        chk = requests.get(f"https://stablehorde.net/api/v2/generate/check/{job_id}", timeout=10)
        chk.raise_for_status()
        cdata = chk.json()
        if cdata.get("done"):
            break
        wait_est = int(cdata.get("wait_time") or 0)
        if api_key == "0000000000" and wait_est > 90:
            raise RuntimeError(
                f"AI Horde anonymous queue too busy (~{wait_est}s wait). "
                "Add a free CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN (50-100 imgs/day, no card) or free HORDE_API_KEY."
            )
    else:
        raise TimeoutError("AI Horde image generation timed out.")

    status = requests.get(f"https://stablehorde.net/api/v2/generate/status/{job_id}", timeout=15)
    status.raise_for_status()
    gens = status.json().get("generations") or []
    if not gens or not gens[0].get("img"):
        raise RuntimeError("AI Horde returned no generated image.")
    img_ref = gens[0]["img"]
    if img_ref.startswith("http"):
        img_resp = requests.get(img_ref, timeout=20)
        img_resp.raise_for_status()
        ctype = (img_resp.headers.get("Content-Type") or "image/webp").split(";")[0].strip()
        return img_resp.content, ctype
    return base64.b64decode(img_ref), "image/webp"


def generate_image(
    prompt: str,
    provider: str = "auto",
    width: int = 1024,
    height: int = 1024,
) -> tuple[bytes, str, str]:
    """
    Generate a high-quality watermark-free image with multi-provider fallback:
    Cloudflare Workers AI (FLUX.1-schnell, 10k free neurons/day) -> NVIDIA FLUX ->
    FLUX.1-schnell (ZeroGPU) -> Z-Image-Turbo (ZeroGPU) -> FLUX.1-dev (ZeroGPU) ->
    Gemini Imagen -> AI Horde (photorealistic, fast-fail on long queues).
    (Pollinations is excluded from auto fallback because free traffic adds watermarks.)
    Returns (image_bytes, mime_type, used_provider).
    """
    clean_prompt = _clean_image_prompt(prompt)
    if not clean_prompt:
        raise ValueError("Image prompt cannot be empty.")

    req = (provider or "auto").strip().lower()
    default_order = ["cf_flux2", "cf_phoenix", "cf_lucid", "cloudflare", "nvidia", "flux", "z_image", "huggingface", "gemini", "horde"]
    zerogpu_providers = {"flux", "z_image", "huggingface"}
    if req in default_order:
        order = [req] + [p for p in default_order if p != req]
    elif req == "pollinations":
        order = ["pollinations"] + default_order
    else:
        order = default_order

    errors: list[str] = []
    for pname in order:
        if pname != req and pname in zerogpu_providers and _img_on_cooldown("zerogpu"):
            errors.append(f"{pname}: zerogpu daily quota cooldown")
            continue
        if pname != req and _img_on_cooldown(pname):
            errors.append(f"{pname}: cooldown")
            continue
        try:
            if pname == "cf_flux2":
                img_bytes, mime = _generate_image_cloudflare_model(clean_prompt, "@cf/black-forest-labs/flux-2-dev", width, height)
                label = "FLUX.2-dev"
            elif pname == "cf_phoenix":
                img_bytes, mime = _generate_image_cloudflare_model(clean_prompt, "@cf/leonardo/phoenix-1.0", width, height)
                label = "Leonardo Phoenix 1.0"
            elif pname == "cf_lucid":
                img_bytes, mime = _generate_image_cloudflare_model(clean_prompt, "@cf/leonardo/lucid-origin", width, height)
                label = "Leonardo Lucid Origin"
            elif pname == "cloudflare":
                img_bytes, mime = _generate_image_cloudflare(clean_prompt, width, height)
                label = "FLUX.1-schnell (CF)"
            elif pname == "gemini":
                img_bytes, mime = _generate_image_gemini(clean_prompt, width=width, height=height)
                label = "gemini-imagen"
            elif pname == "nvidia":
                img_bytes, mime = _generate_image_nvidia(clean_prompt, width=width, height=height)
                label = "nvidia-flux"
            elif pname == "flux":
                img_bytes, mime = _generate_image_flux_schnell(clean_prompt, width=width, height=height)
                label = "FLUX.1-schnell"
            elif pname == "z_image":
                img_bytes, mime = _generate_image_z_image(clean_prompt, width=width, height=height)
                label = "Z-Image-Turbo"
            elif pname == "huggingface":
                img_bytes, mime = _generate_image_hf(clean_prompt, width=width, height=height)
                label = "FLUX.1-dev"
            elif pname == "pollinations":
                img_bytes, mime = _generate_image_pollinations(clean_prompt, width=width, height=height)
                label = "pollinations"
            else:
                img_bytes, mime = _generate_image_horde(clean_prompt)
                label = "horde"
            return img_bytes, mime, label
        except Exception as err:
            errors.append(f"{pname}: {err}")
            continue

    hint = (
        " Tip: Add free CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN (no credit card, "
        "~50-100 watermark-free FLUX.1-schnell images/day) in Hugging Face Secrets."
    )
    raise RuntimeError("All image generation providers failed: " + "; ".join(errors) + hint)


_AUDIO_VOICE_PRESETS = {
    "core": ("en-US-ChristopherNeural", "-20Hz", "-14%"),
    "brian": ("en-US-BrianMultilingualNeural", "-16Hz", "-10%"),
    "ryan": ("en-GB-RyanNeural", "-18Hz", "-12%"),
    "eric": ("en-US-EricNeural", "-22Hz", "-12%"),
    "guy": ("en-US-GuyNeural", "-18Hz", "-10%"),
}


async def _edge_tts_async(text: str, voice_profile: str = "core") -> bytes:
    import edge_tts

    voice, pitch, rate = _AUDIO_VOICE_PRESETS.get(
        (voice_profile or "core").strip().lower(),
        _AUDIO_VOICE_PRESETS["core"],
    )
    out = io.BytesIO()
    comm = edge_tts.Communicate(text, voice=voice, pitch=pitch, rate=rate)
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            out.write(chunk["data"])
    return out.getvalue()


def _generate_audio_groq_orpheus(text: str, voice_profile: str = "core") -> tuple[bytes, str]:
    """Synthesize natural neural speech via Groq Orpheus v1 (requires one-time terms acceptance)."""
    keys = _get_provider_keys("groq")
    if not keys:
        raise ValueError("GROQ_API_KEY not configured.")
    voice_map = {
        "core": "troy",
        "eric": "austin",
        "ryan": "daniel",
        "brian": "daniel",
        "guy": "troy",
    }
    voice = voice_map.get((voice_profile or "core").lower(), "troy")
    resp = requests.post(
        "https://api.groq.com/openai/v1/audio/speech",
        headers={"Authorization": f"Bearer {keys[0]}", "Content-Type": "application/json"},
        json={"model": "canopylabs/orpheus-v1-english", "input": text[:1800], "voice": voice, "response_format": "wav"},
        timeout=20,
    )
    resp.raise_for_status()
    if len(resp.content) < 500:
        raise RuntimeError("Groq Orpheus returned empty audio.")
    return resp.content, "audio/wav"


def generate_audio_b64(text: str, voice_profile: str = "core") -> tuple[str, str]:
    """
    Synthesize spoken audio file bytes (base64):
    Groq Orpheus v1 (when enabled) -> Edge-TTS (free neural) -> pyttsx3 WAV fallback.
    Returns (audio_b64, audio_mime).
    """
    clean = re.sub(r"```[\s\S]*?```", "", text or "").strip()
    clean = re.sub(r"\s+", " ", clean)[:5000]
    if not clean:
        raise ValueError("Audio text cannot be empty.")

    # Optional neural upgrade: Groq Orpheus v1 (falls through silently to Edge-TTS if terms not yet accepted)
    if os.getenv("ULTRON_PREFER_ORPHEUS_TTS", "0") == "1":
        try:
            ob, om = _generate_audio_groq_orpheus(clean, voice_profile)
            return base64.b64encode(ob).decode("ascii"), om
        except Exception:
            pass

    try:
        try:
            asyncio.get_running_loop()
            # Run in a worker thread when already inside an event loop
            result_box: list[bytes] = []
            err_box: list[Exception] = []

            def _runner():
                try:
                    result_box.append(asyncio.run(_edge_tts_async(clean, voice_profile)))
                except Exception as exc:
                    err_box.append(exc)

            t = threading.Thread(target=_runner, daemon=True)
            t.start()
            t.join(timeout=20.0)
            if err_box:
                raise err_box[0]
            audio_bytes = result_box[0] if result_box else b""
        except RuntimeError:
            audio_bytes = asyncio.run(_edge_tts_async(clean, voice_profile))

        if audio_bytes:
            return base64.b64encode(audio_bytes).decode("ascii"), "audio/mpeg"
    except Exception as edge_err:
        print(f"WARN [Brain]: Edge-TTS audio generation failed ({edge_err}). Falling back to pyttsx3...")

    # Fallback: pyttsx3 local WAV synthesis
    import pyttsx3

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        engine = pyttsx3.init()
        engine.save_to_file(clean, tmp_path)
        engine.runAndWait()
        with open(tmp_path, "rb") as f:
            wav_bytes = f.read()
        if not wav_bytes:
            raise RuntimeError("pyttsx3 produced empty audio output.")
        return base64.b64encode(wav_bytes).decode("ascii"), "audio/wav"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
