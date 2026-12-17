"""Decision 2 설정 스냅샷 — [fork-only: doc_decision].

우선순위: db.meta(`fork_ext:doc_decision:*`) > config.json(`doc_decision`) > 코드 기본값.
`src/settings.py`·`config.example.json` 은 건드리지 않는다. 훅은 진입 시 `snapshot()` 을
한 번만 불러 그 훅이 끝날 때까지 같은 값을 쓴다.
"""
import json
import math
import os
import re

from ... import config as core_config
from ... import db

META_PREFIX = "fork_ext:doc_decision:"
META_ENABLED = META_PREFIX + "enabled"
META_VERIFY_MODE = META_PREFIX + "verify_mode"
META_AUTH_WARNED_AT = META_PREFIX + "auth_warned_at"
META_LAST_STATUS = META_PREFIX + "last_status"
META_RADAR_CACHE = META_PREFIX + "radar_cache"

BACKENDS = ("vertex_gcloud",)
VERIFY_MODES = ("off", "shadow")

DEFAULTS = {
    "enabled": False,
    "backend": "vertex_gcloud",
    "vertex_project": "",
    "vertex_location": "global",
    "gcloud_account": "",
    "gcloud_bin": "",
    "model": "gemini-decision-2",
    "deadline_sec": 45,
    "gcloud_timeout_sec": 15,
    "focus_lens_enabled": True,
    "summary_radar_enabled": True,
    # 관측도 opt-in 이다 — 켜려면 config.json 이나 ⚙ 설정에서 shadow 로 바꾼다.
    "verify_mode": "off",
    "allow_multimodal_media": False,
}

_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LOCATION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ACCOUNT_RE = re.compile(r"^[^\s]{1,254}$")
_BOOL_KEYS = ("enabled", "focus_lens_enabled", "summary_radar_enabled", "allow_multimodal_media")


def _num(value, default, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return max(lo, min(hi, float(value)))


def _str_match(value, pattern, default):
    if isinstance(value, str) and pattern.match(value.strip()):
        return value.strip()
    return default


def _validate(raw: dict) -> dict:
    """config.json 값을 strict 하게 검증한다. 무효 값은 기본값(안전 쪽)으로 떨어진다."""
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for key in _BOOL_KEYS:
        out[key] = src[key] if isinstance(src.get(key), bool) else DEFAULTS[key]
    backend = src.get("backend", DEFAULTS["backend"])
    out["backend"] = backend if isinstance(backend, str) else ""
    out["vertex_project"] = _str_match(src.get("vertex_project"), _PROJECT_RE, "")
    out["vertex_location"] = _str_match(src.get("vertex_location"), _LOCATION_RE, DEFAULTS["vertex_location"])
    out["gcloud_account"] = _str_match(src.get("gcloud_account"), _ACCOUNT_RE, "")
    gbin = src.get("gcloud_bin")
    out["gcloud_bin"] = gbin.strip() if isinstance(gbin, str) and os.path.isabs(gbin.strip()) else ""
    out["model"] = _str_match(src.get("model"), _MODEL_RE, DEFAULTS["model"])
    out["deadline_sec"] = _num(src.get("deadline_sec"), DEFAULTS["deadline_sec"], 1, 120)
    out["gcloud_timeout_sec"] = _num(src.get("gcloud_timeout_sec"), DEFAULTS["gcloud_timeout_sec"], 1, 60)
    mode = src.get("verify_mode", DEFAULTS["verify_mode"])
    out["verify_mode"] = mode if mode in VERIFY_MODES else "off"
    return out


def _meta_json(c, key):
    """(present, value). 손상 JSON 은 present=True, value=None 으로 돌려 안전 폴백을 유도한다."""
    raw = db.get_meta(c, key)
    if raw is None:
        return False, None
    try:
        return True, json.loads(raw)
    except (TypeError, ValueError):
        return True, None


def snapshot(c) -> dict:
    """훅 1회 분의 고정 설정. `enabled` 는 필수값 검증 뒤의 실효 값이다."""
    file_cfg = core_config.CFG.get("doc_decision")
    cfg = _validate(file_cfg if isinstance(file_cfg, dict) else {})
    present, val = _meta_json(c, META_ENABLED)
    if present:
        cfg["enabled"] = val if isinstance(val, bool) else False
    present, val = _meta_json(c, META_VERIFY_MODE)
    if present:
        cfg["verify_mode"] = val if val in VERIFY_MODES else "off"
    cfg["enabled_requested"] = cfg["enabled"]
    # 필수값 Fail-Closed: meta 가 켜져 있어도 백엔드·프로젝트가 없으면 실효 off.
    not_ready = ("unsupported_backend" if cfg["backend"] not in BACKENDS
                 else "missing_vertex_project" if not cfg["vertex_project"] else "")
    cfg["ready"] = not not_ready
    if not cfg["enabled"]:
        cfg["reason"] = "disabled"
    elif not_ready:
        cfg["enabled"] = False
        cfg["reason"] = not_ready
    else:
        cfg["reason"] = "ok"
    return cfg


def mask(value: str) -> dict:
    """식별자 원문을 내보내지 않는다 — 설정 여부와 앞 3자 힌트만."""
    text = value if isinstance(value, str) else ""
    if not text:
        return {"configured": False, "hint": ""}
    return {"configured": True, "hint": (text[:3] + "***") if len(text) >= 6 else "***"}
