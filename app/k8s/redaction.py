"""日志、工具输出、审计和产物的脱敏工具。

安全原则：宁可多脱敏，也不能把 Secret、Token、私钥写进模型上下文或数据库。
- `redact_text`：按常见凭据格式做正则替换；
- `redact_obj`：递归处理字典/列表，按键名和内容双重脱敏；
- `sanitize_secret_resource`：Secret 只保留元数据和键名，绝不返回值。
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "***REDACTED***"

# 键名命中这些值时，整个 value 被替换为 REDACTED
SENSITIVE_KEYS = {
    "password",
    "passwd",
    "pwd",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "authorization",
    "client-key-data",
    "client-key",
    "client-certificate-data",
    "certificate-authority-data",
    "private_key",
    "private-key",
    "secret",
    "stringdata",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "kubeconfig",
}

# 文本中的常见凭据模式
_PATTERNS = [
    # Authorization: Bearer xxx
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1" + REDACTED),
    # 裸 Bearer xxx
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1" + REDACTED),
    # JWT
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), REDACTED),
    # password=xxx / token: xxx / api_key=xxx
    (
        re.compile(
            r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*)[^\s,;\"'}]+"
        ),
        r"\1" + REDACTED,
    ),
    # PEM 私钥
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        REDACTED,
    ),
    # AWS Access Key
    (re.compile(r"(?i)(AKIA|ASIA)[A-Z0-9]{16}"), REDACTED),
]


def redact_text(value: str, *, max_length: int | None = None) -> str:
    """对文本做正则脱敏，可选截断长度。

    截断用于审计/SSE，避免把完整日志写进数据库或前端事件。
    """
    result = value
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    if max_length is not None and len(result) > max_length:
        result = result[:max_length] + "\n...[truncated]"
    return result


def _key_is_sensitive(key: str) -> bool:
    """兼容 kebab-case 和 snake_case 的键名判断。"""
    return key.lower().replace("-", "_") in SENSITIVE_KEYS or key.lower() in SENSITIVE_KEYS


def redact_obj(value: Any, *, depth: int = 0) -> Any:
    """递归脱敏任意 JSON 兼容对象。

    - 最大递归深度 12，防止异常嵌套拖垮服务；
    - 键名为 data/stringData 的字典：保留键名，值全部脱敏；
    - metadata/annotations/labels：保留结构，但对字符串做模式脱敏；
    - 其他敏感键：整个值替换为 REDACTED。
    """
    if depth > 12:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_obj(item, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item, depth=depth + 1) for item in value)
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            # Secret/ConfigMap 的 data 字段：只保留键名
            if key_str == "data" or key_str == "stringData":
                if isinstance(item, dict):
                    result[key] = {k: REDACTED for k in item}
                    continue
            # 标签/注解通常包含人名、URL 等，做模式脱敏但保留结构
            if key_str.lower() in {"metadata", "annotations", "labels"} and isinstance(item, dict):
                result[key] = {
                    k: redact_text(v) if isinstance(v, str) else redact_obj(v, depth=depth + 1)
                    for k, v in item.items()
                }
                continue
            if _key_is_sensitive(key_str):
                result[key] = REDACTED
            else:
                result[key] = redact_obj(item, depth=depth + 1)
        return result
    return value


def sanitize_secret_resource(resource: dict) -> dict:
    """Secret 专用脱敏：只返回元数据、类型和键名，绝不返回值。"""
    metadata = resource.get("metadata", {}) or {}
    return {
        "apiVersion": resource.get("apiVersion"),
        "kind": resource.get("kind", "Secret"),
        "metadata": {
            "name": metadata.get("name"),
            "namespace": metadata.get("namespace"),
            "creationTimestamp": metadata.get("creationTimestamp"),
            "labels": metadata.get("labels", {}),
            "annotations": {
                k: redact_text(str(v))
                for k, v in (metadata.get("annotations") or {}).items()
            },
        },
        "type": resource.get("type"),
        "keys": sorted((resource.get("data") or {}).keys()),
        "stringKeys": sorted((resource.get("stringData") or {}).keys()),
    }


def sanitize_manifest_for_audit(manifest: dict) -> dict:
    """审计清单前的统一入口：Secret 特殊处理，其他对象递归脱敏。"""
    if str(manifest.get("kind", "")).lower() == "secret":
        return sanitize_secret_resource(manifest)
    return redact_obj(manifest)
