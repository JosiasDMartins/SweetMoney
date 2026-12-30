"""
WebSocket Data Sanitization Module

Provides sanitization utilities for WebSocket broadcast data to prevent XSS attacks.
All user-generated content should be sanitized before broadcasting to prevent
injection of malicious HTML/JavaScript.
"""

import html
import logging
import re
from typing import Any, Dict, List, Union
from django.utils.html import strip_tags
from finances.security_logger import SecurityLogger

logger = logging.getLogger(__name__)

_CTRL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]+')
_XSS_PATTERN = re.compile(
    r'(<\s*script\b|javascript\s*:|vbscript\s*:|'
    r'data\s*:\s*(?:text/html|image/svg\+xml|application/xhtml\+xml|text/javascript)|'
    r'\bon[a-z]+\s*=)',
    re.IGNORECASE,
)


def _unescape_all(value: str, max_passes: int = 5) -> str:
    """Iteratively unescape HTML entities until stable (defeats double/nested encoding)."""
    current = value
    for _ in range(max_passes):
        nxt = html.unescape(current)
        if nxt == current:
            break
        current = nxt
    return current


def _safe_log_preview(value: str) -> str:
    """Strip CR/LF control characters to prevent log forging."""
    return value[:100].replace('\r', '\\r').replace('\n', '\\n')


class WebSocketSanitizer:
    """
    Sanitizer for WebSocket broadcast data.

    Strips ALL HTML tags from user-provided content using Django's strip_tags
    plus iterative unescaping, control-char normalization, and dangerous pattern blocking.
    """

    @staticmethod
    def sanitize_string(value: str) -> str:
        """
        Sanitize a single string value.

        Strips ALL HTML tags and attributes to prevent XSS.
        """
        if not isinstance(value, str):
            return value

        # Check raw, iteratively unescaped, and control-char-stripped input
        unescaped_raw = _unescape_all(value)
        normalized_raw = _CTRL_CHARS_RE.sub('', unescaped_raw)
        if _XSS_PATTERN.search(value) or _XSS_PATTERN.search(unescaped_raw) or _XSS_PATTERN.search(normalized_raw):
            logger.warning(f"[WS_SANITIZER] Potential XSS detected and blocked: {_safe_log_preview(value)}")
            SecurityLogger.log_xss_attempt(value, 'websocket_broadcast')
            return "[BLOCKED: Potential XSS]"

        # Iteratively strip HTML tags until stable (up to 10 passes; block if still mutating)
        cleaned = value
        converged = False
        for _ in range(10):
            next_cleaned = strip_tags(cleaned)
            if next_cleaned == cleaned:
                converged = True
                break
            cleaned = next_cleaned
        if not converged:
            logger.warning(f"[WS_SANITIZER] Non-converging nested HTML blocked: {_safe_log_preview(value)}")
            SecurityLogger.log_xss_attempt(value, 'websocket_broadcast')
            return "[BLOCKED: Potential XSS]"

        # Re-check after tag stripping in case obfuscation formed a dangerous pattern
        unescaped_clean = _unescape_all(cleaned)
        normalized_clean = _CTRL_CHARS_RE.sub('', unescaped_clean)
        if _XSS_PATTERN.search(cleaned) or _XSS_PATTERN.search(unescaped_clean) or _XSS_PATTERN.search(normalized_clean):
            logger.warning(f"[WS_SANITIZER] Potential XSS detected and blocked: {_safe_log_preview(value)}")
            SecurityLogger.log_xss_attempt(value, 'websocket_broadcast')
            return "[BLOCKED: Potential XSS]"

        return cleaned

    @staticmethod
    def sanitize_dict(data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Recursively sanitize all string keys and values in a dictionary.
        """
        sanitized = {}

        for key, value in data.items():
            safe_key = WebSocketSanitizer.sanitize_string(key) if isinstance(key, str) else key
            if isinstance(value, str):
                sanitized[safe_key] = WebSocketSanitizer.sanitize_string(value)
            elif isinstance(value, dict):
                sanitized[safe_key] = WebSocketSanitizer.sanitize_dict(value)
            elif isinstance(value, list):
                sanitized[safe_key] = WebSocketSanitizer.sanitize_list(value)
            else:
                sanitized[safe_key] = value

        return sanitized

    @staticmethod
    def sanitize_list(data: List[Any]) -> List[Any]:
        """
        Recursively sanitize all string values in a list.

        Args:
            data: List to sanitize

        Returns:
            list: Sanitized list
        """
        sanitized = []

        for item in data:
            if isinstance(item, str):
                sanitized.append(WebSocketSanitizer.sanitize_string(item))
            elif isinstance(item, dict):
                sanitized.append(WebSocketSanitizer.sanitize_dict(item))
            elif isinstance(item, list):
                sanitized.append(WebSocketSanitizer.sanitize_list(item))
            else:
                sanitized.append(item)

        return sanitized

    @staticmethod
    def sanitize_for_broadcast(data: Union[Dict, List, str, Any]) -> Union[Dict, List, str, Any]:
        """
        Main sanitization function for WebSocket broadcasts.

        Sanitizes any data structure (dict, list, string) recursively.

        Args:
            data: Data to sanitize (can be dict, list, string, or primitive)

        Returns:
            Sanitized data in the same structure

        Example:
            >>> data = {
            ...     'type': 'transaction_created',
            ...     'transaction': {
            ...         'description': 'Lunch at <script>alert("XSS")</script> cafe',
            ...         'amount': 25.50
            ...     }
            ... }
            >>> sanitized = WebSocketSanitizer.sanitize_for_broadcast(data)
            >>> print(sanitized['transaction']['description'])
            'Lunch at  cafe'  # Script tag removed
        """
        if isinstance(data, dict):
            return WebSocketSanitizer.sanitize_dict(data)
        elif isinstance(data, list):
            return WebSocketSanitizer.sanitize_list(data)
        elif isinstance(data, str):
            return WebSocketSanitizer.sanitize_string(data)
        else:
            # Primitive types (int, float, bool, None) - pass through
            return data


def sanitize_broadcast_data(data: Union[Dict, List, str, Any]) -> Union[Dict, List, str, Any]:
    """
    Convenience function for sanitizing WebSocket broadcast data.

    This is the main function that should be called before broadcasting
    any user-generated content via WebSocket.

    Args:
        data: Data to sanitize

    Returns:
        Sanitized data

    Example:
        from finances.websocket_sanitizer import sanitize_broadcast_data
        from finances.websocket_utils import WebSocketBroadcaster

        # Sanitize before broadcasting
        safe_data = sanitize_broadcast_data({
            'type': 'notification',
            'message': user_input  # Potentially dangerous
        })

        WebSocketBroadcaster.broadcast_to_family(family_id, safe_data)
    """
    return WebSocketSanitizer.sanitize_for_broadcast(data)
