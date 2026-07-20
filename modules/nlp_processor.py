import json
import hashlib
import time
import logging
from typing import Dict, Any, Tuple, List, Optional
from typing_extensions import Literal
from pydantic import BaseModel, Field
from core.config_loader import LLMProviderConfig
from core.persistence import PersistenceManager

logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = """You are a high-performance Email Triage AI. Your goal is to extract maximum utility from an email with minimum tokens.

CRITICAL RULES:
1. **Summary (Balanced)**: Exactly one sentence. Use the structure "[Sender] [Action/Event] regarding [Subject/Product], [Crucial Status/Deadline]".
   Avoid filler phrases like "This email is about...".
2. **Key Entities**: Extract ONLY the following if present:
   - Specific Identifiers: Order numbers, tracking IDs, flight confirmation codes.
   - Specific Deadlines: Dates and times for actions or arrivals.
   - Money/Amounts: Total costs or refunds.
   - Key People/Locations: Relevant specific names or destinations.
3. **Priority Triage**:
   - HIGH: Security alerts, urgent human-to-human requests needing immediate reply, or severe service outages.
   - MEDIUM: Scheduled events (flights, meetings), expiring deadlines (>24h), or non-urgent human inquiries.
   - LOW: Transactional receipts, shipping notifications, newsletters, or generic status updates.
   - SPAM: Unsolicited marketing, obvious junk.

Output strictly in JSON conforming to this schema:
{
  "priority": "High/Medium/Low/Spam",
  "summary": "...",
  "key_entities": ["str"],
  "action_required": true/false
}"""


class LLMResponse(BaseModel):
    original_uid: int
    priority: Literal["High", "Medium", "Low", "Spam", "Error"] = Field(description="One of: High, Medium, Low, Spam, Error (for dead letter quarantine)")
    summary: str = Field(description="A one sentence summary of the email")
    key_entities: List[str] = Field(default=[], description="List of key entities extracted")
    action_required: bool = Field(description="Does this require human action?")
    is_truncated: bool = Field(description="Whether the original body was truncated before processing")

class NLPProcessor:
    def __init__(self, config: LLMProviderConfig, persistence: PersistenceManager,
                 is_dry_run: bool = False, force_reprocess: bool = False,
                 system_prompt: Optional[str] = None):
        self.config = config
        self.persistence = persistence
        self.dry_run = is_dry_run
        self.force_reprocess = force_reprocess
        self._system_prompt = system_prompt
        self.client = None
        self._last_call_time: Optional[float] = None
        self.last_cache_hit: bool = False

        # Warn for non-local LLM providers about API costs
        if config.provider_type not in ("ollama", "local"):
            logger.warning(
                f"Using remote LLM provider '{config.provider_type}' (model={config.model}). "
                f"API calls incur costs. Rate limit: {config.rate_limit_rpm} RPM."
            )

    def _compute_version_key(self) -> str:
        """Compute a cache version key that includes prompt identity.

        When a custom system_prompt is provided, the key encodes both the
        model name and an 8-char SHA-256 fingerprint of the prompt so that
        prompt changes automatically invalidate the cache for new emails
        without clearing old cached results.
        """
        if self._system_prompt is not None:
            prompt_hash = hashlib.sha256(self._system_prompt.encode()).hexdigest()[:8]
            return f"{self.config.model}|p:{prompt_hash}"
        return self.config.model

    @property
    def version_key(self) -> str:
        return self._compute_version_key()

    def _init_client(self):
        if self.client is None and not self.dry_run:
            from openai import OpenAI
            api_key = self.config.get_api_key()
            base_url = self.config.get_base_url()
            extra_headers = self.config.get_extra_headers()
            self.client = OpenAI(
                api_key=api_key,
                base_url=base_url,
                default_headers=extra_headers or None
            )

    def _throttle(self):
        """Fixed-interval throttle based on rate_limit_rpm. Concurrency=1 (serial)."""
        rpm = self.config.rate_limit_rpm
        if rpm <= 0:
            return
        min_interval = 60.0 / rpm
        if self._last_call_time is not None:
            elapsed = time.time() - self._last_call_time
            if elapsed < min_interval:
                sleep_time = min_interval - elapsed
                logger.info(f"Rate limit: waiting {sleep_time:.1f}s before next LLM call")
                time.sleep(sleep_time)
        self._last_call_time = time.time()

    def _truncate_content(self, body: str) -> Tuple[str, bool]:
        limit = self.config.max_content_length
        if body and len(body) > limit:
            return body[:limit], True
        return body or "", False

    def process_email(self, email_data: Dict[str, Any], content_hash: str) -> LLMResponse:
        """
        Process an email through LLM with cache-first strategy.

        Cache behavior:
        - Cache HIT + not force_reprocess → return cached result (no LLM call)
        - Cache HIT + force_reprocess → call LLM and overwrite cache
        - Cache MISS → call LLM and write to cache
        """
        body = email_data.get("body", "")
        truncated_body, is_truncated = self._truncate_content(body)
        uid = email_data.get("uid")

        if self.dry_run:
            logger.info(f"[DRY-RUN] Simulating NLP for email UID {uid}")
            return LLMResponse(
                original_uid=uid or 0,
                priority="Medium",
                summary=f"Dry-run simulated summary for {email_data.get('subject', 'No Subject')}",
                key_entities=["DryRunEntity"],
                action_required=False,
                is_truncated=is_truncated
            )

        # ── Cache check (unless force_reprocess) ──────────────────────
        if not self.force_reprocess:
            cached = self.persistence.get_cached_nlp(content_hash, model_version=self._compute_version_key())
            if cached:
                logger.debug(f"NLP cache HIT for UID {uid} (hash={content_hash})")
                self.last_cache_hit = True
                return LLMResponse(**cached)

        # ── Rate limit ────────────────────────────────────────────────
        self.last_cache_hit = False
        self._throttle()

        # ── LLM call ─────────────────────────────────────────────────
        result = self._call_llm(email_data, truncated_body, is_truncated, uid)

        # ── Persist to cache ─────────────────────────────────────────
        self.persistence.put_cached_nlp(
            content_hash=content_hash,
            account_id=email_data.get("account_id", ""),
            uid=uid or 0,
            result=result.model_dump(),
            model_version=self._compute_version_key()
        )

        return result

    def _call_llm(self, email_data: Dict[str, Any], truncated_body: str,
                  is_truncated: bool, uid: Optional[int]) -> LLMResponse:
        """Execute the actual LLM API call."""
        self._init_client()

        system_prompt = self._system_prompt or DEFAULT_SYSTEM_PROMPT
        
        user_prompt = f"""
        Subject: {email_data.get('subject', 'None')}
        Sender: {email_data.get('sender', 'None')}
        Date: {email_data.get('date', 'None')}
        
        Body:
        {truncated_body}
        """

        try:
            response = self.client.chat.completions.create(
                model=self.config.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                response_format={"type": "json_object"},
                temperature=0.0
            )
            
            content = response.choices[0].message.content
            parsed_json = json.loads(content)
            
            return LLMResponse(
                original_uid=uid or 0,
                priority=parsed_json.get("priority", "Low"),
                summary=parsed_json.get("summary", "Failed to summarize"),
                key_entities=parsed_json.get("key_entities", []),
                action_required=parsed_json.get("action_required", False),
                is_truncated=is_truncated
            )
            
        except Exception as e:
            logger.debug(f"LLM processing failed for UID {uid}: {e}")
            raise RuntimeError(f"NLP failed: {str(e)}") from e
