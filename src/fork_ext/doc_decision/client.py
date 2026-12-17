"""Vertex AI `decisions` REST 클라이언트 — [fork-only: doc_decision].

표준 라이브러리만 쓴다. 모든 대기(gcloud·락·HTTP·백오프)는 훅당 벽시계 데드라인 안에서만
일어난다. 여기서 나는 예외는 `hooks.py` 공개 경계에서 전부 흡수되므로 코어의 쿼터 분류
(`engines._QUOTA_MARKERS`)에 닿지 않는다. 예외 메시지에도 쿼터 문구를 넣지 않는다.
"""
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request

from ... import config as core_config
from ... import db, notify
from . import config as dd_config

ENDPOINT_TMPL = "https://aiplatform.googleapis.com/v1beta1/projects/{project}/locations/{location}/decisions"
HTTP_TIMEOUT_CAP = 25.0
TOKEN_TTL_SEC = 45 * 60
NEGATIVE_TTL_SEC = 5 * 60
AUTH_WARN_INTERVAL_SEC = 6 * 3600
BACKOFF_SEC = (5.0, 12.0)
MAX_RETRIES = 2
STDERR_CAP = 160

_ENV_KEYS = {"HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR"}
_ENV_PREFIXES = ("LC_", "CLOUDSDK_", "XDG_")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+")
_TOKEN_RE = re.compile(r"ya29\.\S+")

# 프로세스 내 캐시. 모든 접근은 _lock 아래에서만 갱신한다.
_lock = threading.Lock()
_token = {"value": "", "key": None, "expires": 0.0}
_negative = {"key": None, "until": 0.0, "reason": ""}

# 테스트에서 가로챌 수 있도록 모듈 속성으로 둔다.
_sleep = time.sleep
_monotonic = time.monotonic


class DecisionError(Exception):
    """포크 내부 실패. `code` 는 이벤트에 남기는 마스킹된 유형 문자열이다."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


class DeadlineExceeded(DecisionError):
    pass


class AuthError(DecisionError):
    """gcloud 토큰 발급 실패 또는 401 재시도 실패 — 6시간 1회 알림 대상."""


class HttpError(DecisionError):
    def __init__(self, status: int, detail: str = ""):
        super().__init__(f"http_{status}", detail)
        self.status = status


class Deadline:
    """훅 진입 시 고정하는 벽시계 데드라인."""

    def __init__(self, seconds: float):
        self.end = _monotonic() + max(0.0, float(seconds))

    def remaining(self) -> float:
        return self.end - _monotonic()


def reset_caches():
    """테스트·프로세스 재기동 모사용."""
    with _lock:
        _token.update(value="", key=None, expires=0.0)
        _negative.update(key=None, until=0.0, reason="")


def redact(text: str, project: str = "") -> str:
    out = _EMAIL_RE.sub("<email>", str(text or ""))
    out = _TOKEN_RE.sub("<token>", out)
    if project:
        out = out.replace(project, "<project>")
    return out.strip()[:STDERR_CAP]


def resolve_gcloud(cfg: dict) -> str:
    """override → config.resolve_bin("gcloud") → ~/google-cloud-sdk/bin/gcloud."""
    override = cfg.get("gcloud_bin") or ""
    if override and os.path.isabs(override) and os.path.isfile(override):
        return override
    found = core_config.resolve_bin("gcloud")
    if os.path.isabs(found):
        return found
    sdk = os.path.expanduser("~/google-cloud-sdk/bin/gcloud")
    if os.path.isfile(sdk):
        return sdk
    raise AuthError("gcloud_not_found")


def minimal_env() -> dict:
    """gcloud 전용 최소 환경. PATH 만 보강값을 쓰고 비밀 키(GH_TOKEN 등)는 넘기지 않는다."""
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEYS or k.startswith(_ENV_PREFIXES)}
    env["PATH"] = core_config.subprocess_env().get("PATH", "")
    return env


def _run_gcloud(cfg: dict, timeout: float) -> str:
    cmd = [resolve_gcloud(cfg), "auth", "print-access-token"]
    if cfg.get("gcloud_account"):
        cmd.append(f"--account={cfg['gcloud_account']}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=minimal_env(), check=False)
    except subprocess.TimeoutExpired as e:
        raise AuthError("gcloud_timeout") from e
    except OSError as e:
        raise AuthError("gcloud_os_error", redact(str(e), cfg.get("vertex_project", ""))) from e
    tok = (r.stdout or "").strip()
    if r.returncode != 0 or not tok:
        raise AuthError("gcloud_failed", redact(r.stderr or "", cfg.get("vertex_project", "")))
    return tok


def get_token(cfg: dict, deadline: Deadline, stale: str = "") -> str:
    """캐시된 토큰을 쓰거나 gcloud 로 1회 발급한다. `stale` 은 401 을 받은 토큰이다."""
    key = (cfg.get("gcloud_bin") or "", cfg.get("gcloud_account") or "")
    remaining = deadline.remaining()
    if remaining <= 0:
        raise DeadlineExceeded("deadline")
    # 락 대기도 데드라인 안에서만 — 넘기면 즉시 fail-open.
    if not _lock.acquire(timeout=remaining):
        raise DeadlineExceeded("lock_timeout")
    try:
        now = _monotonic()
        if _negative["key"] == key and _negative["until"] > now:
            raise AuthError("auth_negative_cached", _negative["reason"])
        if (_token["value"] and _token["key"] == key and _token["expires"] > now
                and _token["value"] != stale):
            return _token["value"]
        remaining = deadline.remaining()
        if remaining <= 0:
            raise DeadlineExceeded("deadline")
        try:
            tok = _run_gcloud(cfg, min(float(cfg.get("gcloud_timeout_sec") or 15), remaining))
        except AuthError as e:
            if _token["key"] == key:
                _token.update(value="", key=None, expires=0.0)
            _negative.update(key=key, until=_monotonic() + NEGATIVE_TTL_SEC, reason=e.code)
            raise
        _token.update(value=tok, key=key, expires=_monotonic() + TOKEN_TTL_SEC)
        _negative.update(key=None, until=0.0, reason="")
        return tok
    finally:
        _lock.release()


def _invalidate_after_auth_failure(cfg: dict, code: str, deadline: Deadline):
    """토큰 캐시를 비우고 negative 캐시를 건다. 락을 데드라인 안에 못 잡으면 건너뛴다."""
    key = (cfg.get("gcloud_bin") or "", cfg.get("gcloud_account") or "")
    if not _lock.acquire(timeout=max(0.0, deadline.remaining())):
        return
    try:
        if _token["key"] == key:
            _token.update(value="", key=None, expires=0.0)
        _negative.update(key=key, until=_monotonic() + NEGATIVE_TTL_SEC, reason=code)
    finally:
        _lock.release()


def _retry_after(err: urllib.error.HTTPError) -> float | None:
    try:
        raw = (err.headers or {}).get("Retry-After")
        if raw is None or not str(raw).strip():
            return None
        val = float(raw)
        return val if (math.isfinite(val) and val >= 0.0) else None
    except (TypeError, ValueError):
        return None


def _parse_usage(resp: dict) -> int:
    u = resp.get("usageMetadata") or resp.get("usage") or {}
    if isinstance(u, dict):
        for k in ("promptTokenCount", "totalTokenCount", "inputTokens", "total_input_tokens", "total_tokens"):
            val = u.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                return int(val)
    return 0


def post_decisions(cfg: dict, input_text: str, questions: dict, deadline: Deadline) -> dict:
    """`decisions` 호출 1건. 반환: {"response": dict, "elapsed_ms": int, "input_tokens": int}."""
    project = cfg["vertex_project"]
    url = ENDPOINT_TMPL.format(project=project, location=cfg.get("vertex_location") or "global")
    body = json.dumps({"model": cfg["model"], "input": input_text, "questions": questions},
                      ensure_ascii=False).encode("utf-8")
    t0 = _monotonic()
    token = get_token(cfg, deadline)
    auth_retried = False
    retries = 0
    while True:
        remaining = deadline.remaining()
        if remaining <= 0:
            raise DeadlineExceeded("deadline")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}",
            "X-Goog-User-Project": project,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=min(HTTP_TIMEOUT_CAP, remaining)) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise DecisionError("bad_response")
            return {"response": parsed, "elapsed_ms": int((_monotonic() - t0) * 1000),
                    "input_tokens": _parse_usage(parsed)}
        except urllib.error.HTTPError as e:
            status = int(e.code or 0)
            if status == 401:
                if auth_retried:
                    _invalidate_after_auth_failure(cfg, "http_401", deadline)
                    raise AuthError("auth_expired") from None
                auth_retried = True
                token = get_token(cfg, deadline, stale=token)
                continue
            if status == 429 or 500 <= status < 600:
                if retries >= MAX_RETRIES:
                    raise HttpError(status) from None
                wait = _retry_after(e)
                if wait is None:
                    wait = BACKOFF_SEC[min(retries, len(BACKOFF_SEC) - 1)]
                if wait >= deadline.remaining():
                    raise DeadlineExceeded("retry_after_exceeds_deadline") from None
                retries += 1
                _sleep(max(0.0, wait))
                continue
            raise HttpError(status) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise DecisionError("transport_error", type(e).__name__) from None
        except ValueError:
            raise DecisionError("bad_response") from None


def warn_auth_expired(c, card_key: str | None, code: str) -> bool:
    """6시간에 1번만 알린다. 프로세스를 넘는 정본은 db.meta 이고, 조건부 UPSERT 로 원자화한다."""
    now = time.time()
    cur = c.execute(
        "INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v "
        "WHERE COALESCE(CAST(meta.v AS REAL), 0.0) <= ?",
        (dd_config.META_AUTH_WARNED_AT, repr(now), now - AUTH_WARN_INTERVAL_SEC),
    )
    if cur.rowcount != 1:
        return False
    db.log_event(c, "doc_decision_auth_expired", card_key, {"error": code})
    notify.send("Lookout Doc Decision 인증 만료",
                "gcloud 재로그인이 필요합니다. Slice 1 모드로 폴백 중입니다.",
                group="lookout-doc-decision")
    return True
