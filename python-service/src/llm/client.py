import os
import time
import logging
import json
import re
from typing import Optional, Any
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


class LLMClient:
    """
    Unified LLM client supporting:
      - LLM_PROVIDER=gemini     -> Google Generative AI (google-generativeai)
      - LLM_PROVIDER=openrouter -> OpenRouter (OpenAI-compatible via `openai` SDK)

    Selection:
      LLM_PROVIDER env var controls the provider. Defaults to "gemini" for
      backward compatibility. If provider is "openrouter" but
      OPENROUTER_API_KEY is missing, it falls back to gemini if available.

    Model selection:
      - Gemini:    GEMINI_MODEL (default: gemini-2.5-flash)
      - OpenRouter: OPENROUTER_MODEL (default: google/gemma-4-31b-it:free)
        Also aliased as LLM_MODEL / OPENAI_MODEL for convenience.
        Browse free models at https://openrouter.ai/models?maxPrice=0

    OpenRouter free model examples:
      - meta-llama/llama-3.1-8b-instruct:free
      - meta-llama/llama-3.3-70b-instruct:free
      - google/gemma-4-31b-it:free
      - mistralai/mistral-7b-instruct:free
      - deepseek/deepseek-r1:free
      - qwen/qwen-2.5-7b-instruct:free
      - openai/gpt-oss-20b:free  (if available)

    Rate limiting:
      LLM_MIN_SLEEP (default 1.0s for OpenRouter, 4.0s for Gemini free tier)
    """
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(LLMClient, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self.provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        # normalize aliases
        if self.provider in ("openai", "open-router", "open_router"):
            self.provider = "openrouter"

        self.min_sleep = float(os.getenv("LLM_MIN_SLEEP", "4.0" if self.provider == "gemini" else "1.0"))
        self.last_call_time = 0.0
        self.input_token_limit = 30000  # ~120k chars safety cap
        self.model = None          # Gemini GenerativeModel
        self.openai_client = None  # OpenAI client for OpenRouter
        self.model_name = ""
        self.api_key: Optional[str] = None

        # (re-enabled for demo: OpenRouter — was disabled when external
        #  requests appeared blocked; re-tested live and working)
        if self.provider == "openrouter":
            self._init_openrouter()
            if self.openai_client is None:
                logger.error("[LLMClient] OpenRouter selected but OPENROUTER_API_KEY is missing/invalid. Set it in python-service/.env (get key from https://openrouter.ai/keys)")
        else:
            self._init_gemini()
            if self.model is None:
                logger.error("[LLMClient] Gemini selected but GEMINI_API_KEY is missing/invalid. Set it in python-service/.env")

        self._initialized = True

    # ── Provider initializers ────────────────────────────────────────

    def _init_gemini(self):
        import google.generativeai as genai  # lazy import
        self.api_key = os.getenv("GEMINI_API_KEY")
        self.model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        is_placeholder = (
            not self.api_key
            or self.api_key.strip().lower().startswith("your")
            or "your_" in self.api_key.lower()
            or "placeholder" in self.api_key.lower()
        )
        if is_placeholder:
            logger.warning("[LLMClient] No valid GEMINI_API_KEY found. Set GEMINI_API_KEY in python-service/.env")
            self.model = None
            return
        try:
            genai.configure(api_key=self.api_key)
            self.model = genai.GenerativeModel(self.model_name)
            logger.info(f"[LLMClient] Gemini initialized: model={self.model_name}, min_sleep={self.min_sleep}s")
        except Exception as e:
            logger.error(f"[LLMClient] Failed to init Gemini: {e}")
            self.model = None

    def _init_openrouter(self):
        try:
            from openai import OpenAI
        except ImportError:
            logger.error("[LLMClient] `openai` package not installed. Run `uv add openai` or `pip install openai`.")
            return

        self.api_key = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENAI_API_KEY", "")
        # Model resolution order: OPENROUTER_MODEL > LLM_MODEL > OPENAI_MODEL > default free model
        self.model_name = (
            os.getenv("OPENROUTER_MODEL")
            or os.getenv("LLM_MODEL")
            or os.getenv("OPENAI_MODEL")
            or "google/gemma-4-31b-it:free"
        )

        is_placeholder = (
            not self.api_key
            or self.api_key.strip().lower().startswith("your")
            or "your_" in self.api_key.lower()
            or "placeholder" in self.api_key.lower()
        )
        if is_placeholder:
            logger.warning("[LLMClient] No valid OPENROUTER_API_KEY found. Set OPENROUTER_API_KEY in python-service/.env")
            self.openai_client = None
            return

        base_url = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        # Optional headers recommended by OpenRouter for ranking/analytics
        default_headers = {}
        site_url = os.getenv("OPENROUTER_SITE_URL", "http://localhost:8000")
        app_name = os.getenv("OPENROUTER_APP_NAME", "Rift_AutoCure")
        if site_url:
            default_headers["HTTP-Referer"] = site_url
        if app_name:
            default_headers["X-Title"] = app_name

        try:
            self.openai_client = OpenAI(
                api_key=self.api_key,
                base_url=base_url,
                default_headers=default_headers if default_headers else None,
            )
            logger.info(f"[LLMClient] OpenRouter initialized: model={self.model_name}, base_url={base_url}, min_sleep={self.min_sleep}s")
        except Exception as e:
            logger.error(f"[LLMClient] Failed to init OpenRouter client: {e}")
            self.openai_client = None

    # ── Helpers ─────────────────────────────────────────────────────

    def is_ready(self) -> bool:
        """Whether the active provider is configured and ready."""
        if self.provider == "openrouter":
            return self.openai_client is not None
        return self.model is not None

    # Backwards-compat: some code checks `if not client.model`
    @property
    def is_gemini(self) -> bool:
        return self.provider == "gemini"

    @property
    def is_openrouter(self) -> bool:
        return self.provider == "openrouter"

    def _wait_for_rate_limit(self):
        elapsed = time.time() - self.last_call_time
        if elapsed < self.min_sleep:
            sleep_time = self.min_sleep - elapsed
            logger.debug(f"[LLMClient] Rate limiting: sleeping {sleep_time:.2f}s")
            time.sleep(sleep_time)
        self.last_call_time = time.time()

    # ── Core generation ────────────────────────────────────────────

    def generate_content(self, prompt: str, max_retries: int = 5) -> str:
        """
        Generate content with exponential backoff for 429/503 errors.
        Returns empty string on total failure.
        Dispatches to the active provider.
        """
        if not self.is_ready():
            logger.error(f"[LLMClient] No model configured for provider '{self.provider}'. Check API key in .env")
            return ""

        if len(prompt) > (self.input_token_limit * 4):
            logger.warning(f"[LLMClient] Prompt too long ({len(prompt)} chars), truncating.")
            prompt = prompt[:(self.input_token_limit * 4)]

        # (re-enabled for demo) dispatch to the active provider
        if self.provider == "openrouter":
            return self._generate_openrouter(prompt, max_retries)
        else:
            return self._generate_gemini(prompt, max_retries)

    def _generate_gemini(self, prompt: str, max_retries: int) -> str:
        for attempt in range(max_retries):
            self._wait_for_rate_limit()
            try:
                if os.getenv("DEBUG_LLM"):
                    logger.info(f"[LLMClient:gemini] Sending request (Attempt {attempt+1}/{max_retries})...")
                response = self.model.generate_content(prompt)
                if not response.parts:
                    logger.warning("[LLMClient:gemini] Empty response (possibly safety block).")
                    return ""
                text = response.text
                if not text:
                    logger.warning("[LLMClient:gemini] Response object valid but text is empty.")
                    return ""
                return text
            except Exception as e:
                error_str = str(e).lower()
                is_rate_limit = (
                    "429" in error_str or "quota" in error_str
                    or "resource exhausted" in error_str or "too many requests" in error_str
                )
                if is_rate_limit:
                    wait_time = (2 ** attempt) * 5
                    logger.warning(f"\n⚠️  GEMINI RATE LIMIT (Attempt {attempt+1}/{max_retries}) ⚠️\n   Sleeping {wait_time}s before retry...")
                    time.sleep(wait_time)
                    self.last_call_time = time.time()
                else:
                    logger.error(f"[LLMClient:gemini] Error: {e}")
                    if attempt < max_retries - 1:
                        time.sleep(2)
                    else:
                        return ""
        logger.error("[LLMClient:gemini] Max retries exceeded.")
        return ""

    def _generate_openrouter(self, prompt: str, max_retries: int) -> str:
        for attempt in range(max_retries):
            self._wait_for_rate_limit()
            try:
                if os.getenv("DEBUG_LLM"):
                    logger.info(f"[LLMClient:openrouter] Sending request model={self.model_name} (Attempt {attempt+1}/{max_retries})...")
                # OpenRouter is OpenAI-compatible: use chat completions
                completion = self.openai_client.chat.completions.create(
                    model=self.model_name,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.2,
                )
                text = completion.choices[0].message.content or ""
                if not text.strip():
                    logger.warning("[LLMClient:openrouter] Empty response content.")
                    return ""
                return text
            except Exception as e:
                error_str = str(e).lower()
                is_rate_limit = (
                    "429" in error_str or "quota" in error_str
                    or "resource exhausted" in error_str or "too many requests" in error_str
                    or "rate limit" in error_str
                )
                # OpenRouter free models often return 429 when rate limited
                if is_rate_limit:
                    wait_time = (2 ** attempt) * 5
                    logger.warning(f"\n⚠️  OPENROUTER RATE LIMIT (Attempt {attempt+1}/{max_retries}) model={self.model_name} ⚠️\n   Sleeping {wait_time}s before retry...")
                    time.sleep(wait_time)
                    self.last_call_time = time.time()
                else:
                    # Log full error for debugging (includes model not found, auth errors)
                    logger.error(f"[LLMClient:openrouter] Error (model={self.model_name}): {e}")
                    if attempt < max_retries - 1:
                        time.sleep(2)
                    else:
                        return ""
        logger.error("[LLMClient:openrouter] Max retries exceeded.")
        return ""

    def generate_json(self, prompt: str, default_value: Any = None) -> Any:
        text = self.generate_content(prompt)
        if not text:
            return default_value
        text = re.sub(r"^```[a-z]*\n?", "", text.strip())
        text = re.sub(r"\n?```$", "", text.strip())
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            logger.warning(f"[LLMClient] Failed to parse JSON from response: {text[:200]}...")
            return default_value
