"""HTTP adapter for the platform alert endpoint; no domain scheduling rules."""
import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def _sanitize_alert_error(exc: Exception) -> str:
    """Return a concise, secret-free failure summary for callers and logs."""
    raw = str(exc or "").strip()
    cleaned = re.sub(r"(?i)(bearer\s+)\S+", r"\1[REDACTED]", raw)
    cleaned = re.sub(r"(?i)([?&](?:token|auth|key|secret)=)[^&\s]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"(https?://)[^/@\s]+@", r"\1[REDACTED]@", cleaned)
    cleaned = cleaned[:200]
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}: {cleaned}" if cleaned else f"HTTP {exc.code}"
    return f"{type(exc).__name__}: {cleaned}" if cleaned else type(exc).__name__


def _send_im_alert_impl(
    title: str,
    text: str,
    color: str = "yellow",
    dedup_key: Optional[str] = None,
) -> Tuple[bool, str]:
    """Post alert payload and return (delivered, sanitized_failure_reason)."""
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode():
        logger.info(f"[DRILL_MODE] 已拦截外部 IM 告警推送: {title}")
        return False, "DRILL_MODE intercepted"
    try:
        from lite_agent.core.config_loader import load_config

        api = ((load_config() or {}).get('channels') or {}).get('api') or {}
        url = os.environ.get("LITE_AGENT_ALERT_URL") or f"http://127.0.0.1:{api.get('port', 8887)}/api/v1/alert"
        token = os.environ.get("API_AUTH_TOKEN") or api.get('auth_token', '')
        payload: Dict[str, Any] = {
            "title": title,
            "text": text,
            "color": color,
            "wait_delivery": True,
        }
        if dedup_key:
            payload["dedup_key"] = dedup_key
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            raw_body = response.read().decode('utf-8')
        receipt = json.loads(raw_body) if raw_body else None
        if isinstance(receipt, dict) and receipt.get('status') == 'delivered':
            return True, ""
        if isinstance(receipt, dict):
            return False, f"receipt status={receipt.get('status')!r}"
        return False, "invalid receipt payload"
    except Exception as e:
        reason = _sanitize_alert_error(e)
        logger.debug(f"[send_im_alert] 推送跳过/异常: {reason}")
        return False, reason


def send_im_alert(title: str, text: str, color: str = "yellow", dedup_key: Optional[str] = None) -> bool:
    """Wait for channel confirmation; HTTP acceptance alone is not delivery."""
    ok, _ = _send_im_alert_impl(title=title, text=text, color=color, dedup_key=dedup_key)
    return ok


_DEFAULT_SEND_IM_ALERT = send_im_alert


def send_im_alert_with_reason(
    title: str,
    text: str,
    color: str = "yellow",
    dedup_key: Optional[str] = None,
) -> Tuple[bool, str]:
    """Thread-safe variant returning (delivered, sanitized_failure_reason) without mutating logger levels."""
    if send_im_alert is not _DEFAULT_SEND_IM_ALERT:
        try:
            ok = bool(send_im_alert(title=title, text=text, color=color, dedup_key=dedup_key))
            return (True, "") if ok else (False, "channel unavailable or delivery rejected")
        except Exception as e:
            return False, _sanitize_alert_error(e)
    return _send_im_alert_impl(title=title, text=text, color=color, dedup_key=dedup_key)

