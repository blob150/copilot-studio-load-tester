"""
Copilot Studio Direct-to-Engine (D2E) conversation client.

Endpoint shape (per Microsoft 365 Agents SDK CopilotStudio.Client):
  START:    POST {base}/bots/{schema}/conversations?api-version=2022-03-01-preview
  CONTINUE: POST {base}/bots/{schema}/conversations/{conversationId}?api-version=...
  where base = https://{host}/copilotstudio/dataverse-backed/authenticated

Auth: Authorization: Bearer <Entra token, scope api.powerplatform.com/.default>

The response is a Bot Framework activity stream. The real wire format (SSE
'text/event-stream' vs application/json) and the THROTTLE response shape are things
we capture empirically — so this client:
  * requests SSE but tolerates JSON,
  * returns the raw body + parsed activities + status + latency,
  * flags throttling (HTTP 429 or error activities) explicitly.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import requests

API_VERSION = "2022-03-01-preview"


@dataclass
class TurnResult:
    ok: bool
    status: int
    latency_ms: float
    conversation_id: str | None
    bot_texts: list[str] = field(default_factory=list)
    throttled: bool = False
    error: str | None = None
    raw: str = ""
    tool_calls: int = 0
    tools: dict = field(default_factory=dict)
    knowledge_hits: int = 0
    user_id: str | None = None   # set by engine.py: which virtual user/session this was
    prompt: str | None = None    # set by engine.py: the prompt text sent (turns only)
    account: str | None = None   # set by engine.py: the REAL pooled-account username
                                  # that backed this session (e.g. "alice@contoso.com"),
                                  # distinct from user_id above which is just the
                                  # synthetic virtual-user label ("vu3"/"smoke0") --
                                  # None for single-account auth modes (static/
                                  # devicecode/confidential), where there's no
                                  # per-session account to report.
    tool_error: bool = False     # True if a downstream tool/connector failed internally
                                 # even though the overall HTTP response was 200 OK
    tool_errors: list = field(default_factory=list)  # [{tool, path, detail}, ...]
    harness_unsupported: bool = False  # True if the agent rejected this D2E call as
                                       # unsupported for its harness (e.g. GitHub
                                       # Copilot harness agents reject this endpoint
                                       # outright with HTTP 200 + a canned refusal --
                                       # NOT a real conversation turn, flagged as a
                                       # failure here even though status==200)
    access_denied: bool = False  # True if this identity isn't granted access/sharing
                                  # to the agent at all. Confirmed (this session) to
                                  # ALWAYS come back as HTTP 200 + ok-looking activities
                                  # -- i.e. invisible as a load-test "error" unless
                                  # specifically detected -- so flagged explicitly here
                                  # rather than left to silently count as a success. Two
                                  # detection paths, since not every endpoint emits both:
                                  # (1) a structured "ClientTraceData"/"ErrorCode" trace
                                  # activity (value.ErrorCode == "AccessToBotDenied"),
                                  # confirmed present on the newer "App"/agenticruntime
                                  # channel; (2) a text-match fallback on the canned
                                  # "You don't have access to talk to this bot" message,
                                  # which is what plain D2E/dataverse-backed responds
                                  # with instead (no structured trace observed there).
    error_code: str | None = None  # The structured ErrorCode value, when detection
                                     # path (1) above is what fired (e.g.
                                     # "AccessToBotDenied") -- None when only the text
                                     # fallback matched, or no error at all.


class D2EClient:
    def __init__(self, host: str, schema: str, api_version: str = API_VERSION,
                 timeout: float = 120.0, channel: str = "dataverse-backed"):
        # `channel` is the path segment(s) between "copilotstudio/" and
        # "/authenticated/bots/..." -- historically always the single literal
        # "dataverse-backed", but a newer "App" channel inserts extra segments
        # ("agenticruntime/3p/dataverse-backed"). Confirmed empirically (this
        # session) that everything else about the endpoint -- auth (same
        # Bearer token/scope), the Bot Framework SSE activity wire format, and
        # how to extract conversation id/text -- is IDENTICAL regardless of
        # channel; only this path segment and (see access_denied above) the
        # error-signaling shape actually differ.
        self.base = (
            f"https://{host}/copilotstudio/{channel}/authenticated/bots/{schema}"
        )
        self.api_version = api_version
        self.timeout = timeout
        self.session = requests.Session()

    # ---- internal ---------------------------------------------------------
    def _headers(self, token: str) -> dict:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            # Ask for streaming; server may still answer JSON — we handle both.
            "Accept": "text/event-stream, application/json",
        }

    @staticmethod
    def _parse_activities(body: str, content_type: str) -> list[dict]:
        """Parse either SSE ('data: {...}' lines) or a JSON body into activities."""
        activities: list[dict] = []
        ct = (content_type or "").lower()
        if "text/event-stream" in ct or body.lstrip().startswith("event:") \
                or "\ndata:" in body or body.lstrip().startswith("data:"):
            for line in body.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    payload = line[len("data:"):].strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        activities.append(json.loads(payload))
                    except json.JSONDecodeError:
                        pass
            if activities:
                return activities
        # Fall back to JSON (single activity, {"activities":[...]}, or a list)
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return activities
        if isinstance(data, dict) and "activities" in data:
            return data["activities"]
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return [data]
        return activities

    # Canned refusal text D2E/dataverse-backed sends when this identity has no
    # access/sharing to the agent at all -- no structured error signal
    # accompanies it on that channel (confirmed: only the newer "App"/
    # agenticruntime channel emits the ClientTraceData/ErrorCode trace below),
    # so this exact phrase is the only detection path available there.
    _ACCESS_DENIED_TEXT = "you don't have access to talk to this bot"

    @staticmethod
    def _extract(activities: list[dict]) -> tuple[str | None, list[str], str | None, bool, str | None]:
        conv_id, texts, err = None, [], None
        access_denied, error_code = False, None
        for a in activities:
            conv = a.get("conversation") or {}
            if conv.get("id"):
                conv_id = conv["id"]
            if a.get("type") == "message" and a.get("text"):
                # bot turns: role 'bot' or simply not the user; capture all text
                if (a.get("from") or {}).get("role") != "user":
                    texts.append(a["text"])
                    if D2EClient._ACCESS_DENIED_TEXT in a["text"].lower():
                        access_denied = True
            if a.get("type") == "error" or a.get("code") or a.get("error"):
                err = json.dumps(a)[:500]
            # Structured, machine-readable signal confirmed on the "App"/
            # agenticruntime channel: a trace activity carrying an ErrorCode
            # (e.g. "AccessToBotDenied") -- preferred over the text match
            # above when present, since it's immune to wording/localization
            # changes. Still HTTP 200 and otherwise activity-shaped like a
            # normal successful turn, which is exactly why it needs explicit
            # detection rather than being left to fall through as "ok".
            if a.get("type") == "trace" and a.get("name") == "ClientTraceData" \
                    and (a.get("valueType") or "").lower() == "errorcode":
                code = (a.get("value") or {}).get("ErrorCode")
                if code:
                    error_code = code
                    if code == "AccessToBotDenied":
                        access_denied = True
        return conv_id, texts, err, access_denied, error_code

    @staticmethod
    def _find_embedded_errors(obj, path: str = "", _depth: int = 0) -> list[dict]:
        """Recursively scan a tool's observation payload for error-shaped fields
        (e.g. 'search_errors', 'errors', 'exception', 'fault') with actual content.
        Generic by design: different tools/connectors (Azure AI Search, Power
        Automate flows, custom connectors) use different field names, so we match on
        any key containing 'error'/'fault'/'exception' rather than hardcoding one
        tool's schema. Returns [{'path': 'observation.search_result.search_errors',
        'detail': <the non-empty value>}, ...]."""
        found: list[dict] = []
        if _depth > 6:   # guard against pathological/cyclic structures
            return found
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_l = k.lower()
                here = f"{path}.{k}" if path else k
                if "error" in key_l or "fault" in key_l or "exception" in key_l:
                    if isinstance(v, list) and v:
                        found.append({"path": here, "detail": v[:5]})
                    elif isinstance(v, dict) and v:
                        found.append({"path": here, "detail": v})
                    elif isinstance(v, str) and v.strip():
                        found.append({"path": here, "detail": v})
                found.extend(D2EClient._find_embedded_errors(v, here, _depth + 1))
        elif isinstance(obj, list):
            for i, item in enumerate(obj[:20]):
                found.extend(D2EClient._find_embedded_errors(item, f"{path}[{i}]", _depth + 1))
        return found

    @staticmethod
    def _extract_tools(activities: list[dict]) -> tuple[int, dict[str, int], int, list[dict]]:
        """Live counting of tool/knowledge-source invocations from plan events, plus
        detection of EMBEDDED tool failures (a downstream service like Azure AI Search
        erroring while the overall HTTP request still returns 200).

        Each real invocation is marked by a 'DynamicPlanStepTriggered' activity whose
        nested value carries:
          - taskDialogId: the tool identifier, e.g. "P:UniversalSearchTool"
          - type: a classification of the step, e.g. "KnowledgeSource" for knowledge
            retrieval (knowledge grounding IS a tool call, tagged with this type)

        Its completion is 'DynamicPlanStepFinished', whose value.observation carries
        the tool's raw result -- this is where a downstream failure (e.g. Azure AI
        Search timing out) shows up even though the agent gracefully degrades and the
        HTTP response is a clean 200. We scan that payload for error-shaped fields.

        We count every trigger event (not distinct names), so an agent calling the
        same tool multiple times isn't undercounted. Returns:
          (total_invocations, {tool_name: invocation_count}, knowledge_hit_count,
           tool_errors) where tool_errors is a list of
          {"tool": name, "path": "...", "detail": ...} for any embedded failure found.
        """
        tool_hist: dict[str, int] = {}
        knowledge = 0
        total = 0
        tool_errors: list[dict] = []
        for a in activities:
            name = a.get("name")
            val = a.get("value")
            if not isinstance(val, dict):
                continue
            if name == "DynamicPlanStepTriggered":
                tid = val.get("taskDialogId") or "unknown"
                label = tid[2:] if isinstance(tid, str) and tid.startswith("P:") else str(tid)
                tool_hist[label] = tool_hist.get(label, 0) + 1
                total += 1
                if val.get("type") == "KnowledgeSource":
                    knowledge += 1
            elif name == "DynamicPlanStepFinished":
                tid = val.get("taskDialogId") or "unknown"
                label = tid[2:] if isinstance(tid, str) and tid.startswith("P:") else str(tid)
                observation = val.get("observation")
                if observation is not None:
                    for err in D2EClient._find_embedded_errors(observation, "observation"):
                        tool_errors.append({"tool": label, **err})
        return total, tool_hist, knowledge, tool_errors[:10]

    @staticmethod
    def _error_detail(raw: str) -> str:
        """Best-effort extraction of a short diagnostic snippet from an error
        response body, so a bare "HTTP 403"/"HTTP 400" etc. doesn't hide the
        actual reason (license/entitlement, environment access policy, DLP
        block, ...) the gateway/API put in the body. Tries the common
        {"error": {"code", "message"}} JSON shape first, falls back to a
        truncated raw-text snippet when the body isn't JSON or doesn't match
        that shape. Returns "" (not raised) on any parse failure -- this is
        purely cosmetic extra detail, never worth failing the request over."""
        if not raw:
            return ""
        try:
            data = json.loads(raw)
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                code = err.get("code", "")
                msg = err.get("message", "")
                detail = "; ".join(p for p in (code, msg) if p)
                if detail:
                    return f": {detail[:300]}"
        except (json.JSONDecodeError, AttributeError):
            pass
        snippet = raw.strip()[:300]
        return f": {snippet}" if snippet else ""

    def _post(self, url: str, token: str, body: dict | None) -> TurnResult:
        t0 = time.perf_counter()
        try:
            r = self.session.post(url, headers=self._headers(token),
                                  json=body if body is not None else {},
                                  timeout=self.timeout)
        except requests.RequestException as e:
            return TurnResult(False, 0, (time.perf_counter() - t0) * 1000,
                              None, error=f"request_exception: {e}")
        latency = (time.perf_counter() - t0) * 1000
        raw = r.text
        throttled = r.status_code == 429
        if throttled:
            return TurnResult(False, r.status_code, latency, None,
                              throttled=True,
                              error=f"HTTP 429; Retry-After={r.headers.get('Retry-After')}",
                              raw=raw)
        if r.status_code >= 400:
            return TurnResult(False, r.status_code, latency, None,
                              error=f"HTTP {r.status_code}{self._error_detail(raw)}", raw=raw)
        acts = self._parse_activities(raw, r.headers.get("Content-Type", ""))
        conv_id, texts, err, access_denied, error_code = self._extract(acts)
        tool_calls, tools, knowledge, tool_errors = self._extract_tools(acts)
        # Some throttle/quota failures come back as 200 + an error activity.
        soft_throttle = bool(err and ("quota" in err.lower() or "throttl" in err.lower()
                                      or "rate" in err.lower()))
        # Some harnesses (observed: GitHub Copilot harness agents) reject this D2E
        # endpoint outright with a canned refusal message, still wrapped as a normal
        # HTTP 200 + message activity + a "turn.complete" event -- no real agent
        # reasoning ever happens. Detect it so it isn't silently counted as success.
        harness_unsupported = any(
            "doesn't support agents built with the" in t and "harness" in t
            for t in texts)
        # access_denied is the OTHER silent-200 failure mode confirmed this
        # session: this identity has no access/sharing to the agent at all.
        # Also must not be left to count as a success.
        ok = err is None and not harness_unsupported and not access_denied
        if harness_unsupported and err is None:
            err = "Harness rejected this endpoint: " + texts[0] if texts else \
                "Harness rejected this endpoint (unsupported)."
        elif access_denied and err is None:
            err = "Access denied: this identity has no access/sharing to this agent" + \
                (f" (ErrorCode={error_code})" if error_code else "") + \
                (" -- " + texts[0] if texts else "")
        return TurnResult(ok=ok, status=r.status_code, latency_ms=latency,
                          conversation_id=conv_id, bot_texts=texts,
                          throttled=soft_throttle, error=err, raw=raw,
                          tool_calls=tool_calls, tools=tools, knowledge_hits=knowledge,
                          tool_error=bool(tool_errors), tool_errors=tool_errors,
                          harness_unsupported=harness_unsupported,
                          access_denied=access_denied, error_code=error_code)

    # ---- public API -------------------------------------------------------
    def start_conversation(self, token: str) -> TurnResult:
        url = f"{self.base}/conversations?api-version={self.api_version}"
        return self._post(url, token, {"emitStartConversationEvent": True})

    def send_message(self, token: str, conversation_id: str, text: str,
                     user_id: str = "loadtest-user") -> TurnResult:
        url = f"{self.base}/conversations/{conversation_id}?api-version={self.api_version}"
        # The continue-conversation endpoint requires the activity WRAPPED in an
        # "activity" property (empirically verified; bare activity returns 400).
        body = {
            "activity": {
                "type": "message",
                "text": text,
                "from": {"id": user_id, "role": "user"},
            }
        }
        return self._post(url, token, body)

    def send_activity(self, token: str, conversation_id: str, activity: dict) -> TurnResult:
        """Send an arbitrary Bot Framework activity instead of a plain text
        message -- e.g. a "value"-type activity submitting an Adaptive Card
        action (used by preflight.py to auto-submit a connector consent
        card's "Allow" action, the same JSON the card's button sends when
        clicked interactively)."""
        url = f"{self.base}/conversations/{conversation_id}?api-version={self.api_version}"
        return self._post(url, token, {"activity": activity})
