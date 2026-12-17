"""코어 훅 진입점 — [fork-only: doc_decision].

공개 함수(on_review · on_verify · enrich_card · handle_get · handle_post)는 어떤 예외도 밖으로
내보내지 않는다. 그래야 HTTP 429 같은 포크 실패가 코어의 엔진 쿼터 분류(tick._requeue_quota ·
engines.is_engine_quota_exception)에 닿지 않는다. 결과는 로컬 DB(cards.payload · events · meta)와
대시보드에만 남기고 GitHub 댓글·다른 LLM 프롬프트로 내보내지 않는다(Focus Lens 제외).
"""
import datetime
import hashlib
import importlib
import json
import math
import time
from types import SimpleNamespace

from ... import db, progress
from . import config as dd_config

MAX_BATCH_FINDINGS = 10
RADAR_CACHE_MAX = 20
DECIDED = ("dismissed", "deferred", "dismiss_pending", "defer_pending")
FAST_REJECT_P_REJ = 0.80
FAST_REJECT_P_FALSE_ALARM = 0.85
_CACHE_FIELDS = ("model", "primary_risk", "contradiction_severity", "agent_readiness",
                 "testability", "top3_axes", "input_tokens", "elapsed_ms")
_RADAR_FIELDS = ("model", "head_sha", "primary_risk", "contradiction_severity", "agent_readiness",
                 "testability", "top3_axes", "lens_injected", "cached", "truncated", "summary_only",
                 "elapsed_ms", "input_tokens", "ran_at", "ran_at_ts")
_VERIFY_FIELDS = ("head_sha", "model", "mode", "verdict", "p_blk", "p_rej", "p_grounded", "p_false_alarm",
                  "agent_impact", "included_full_files_ok", "eligible_for_future_fast_reject",
                  "would_fast_reject", "truncated", "elapsed_ms", "ran_at", "ran_at_ts")

_import_failed_logged = False


# ---- 공통 --------------------------------------------------------------------
def _deps():
    return SimpleNamespace(
        client=importlib.import_module(".client", __package__),
        context=importlib.import_module(".context", __package__),
        prompts=importlib.import_module(".prompts", __package__),
        prompt_tpl=importlib.import_module("...prompt_tpl", __package__),
        prdiff=importlib.import_module("...prdiff", __package__),
        doc_planner=importlib.import_module("...doc_planner", __package__),
        commenter=importlib.import_module("...commenter", __package__),
    )


def _load_deps(c, card_key):
    """지연 import. enabled 상태에서만 부르며, 실패하면 프로세스당 1회 이벤트를 남기고 None."""
    global _import_failed_logged
    try:
        return _deps()
    except ImportError as e:
        if not _import_failed_logged:
            _import_failed_logged = True
            db.log_event(c, "doc_decision_import_failed", card_key,
                         {"module": str(getattr(e, "name", "") or "")[:120]})
        return None


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _error_code(exc) -> str:
    code = getattr(exc, "code", None)
    return str(code) if isinstance(code, str) and code else type(exc).__name__


def _set_last_status(c, hook: str, ok: bool, error: str = ""):
    db.set_meta(c, dd_config.META_LAST_STATUS, json.dumps(
        {"ts": time.time(), "hook": hook, "ok": bool(ok), "error": error[:60]}, ensure_ascii=False))


def _record_failure(c, card_key, hook: str, exc, client=None):
    """실패를 마스킹된 유형으로만 남긴다. 기록 실패도 삼킨다."""
    code = _error_code(exc)
    try:
        db.log_event(c, "doc_decision_error", card_key, {"hook": hook, "error": code})
        _set_last_status(c, hook, False, code)
        if client is not None and isinstance(exc, client.AuthError):
            client.warn_auth_expired(c, card_key, code)
    except Exception:  # noqa: BLE001 — 텔레메트리 실패가 코어로 번지지 않게
        pass
    return code


def _log_once_per_card(c, type_: str, card_key, detail: dict):
    seen = c.execute("SELECT 1 FROM events WHERE type=? AND key=? LIMIT 1", (type_, card_key)).fetchone()
    if not seen:
        db.log_event(c, type_, card_key, detail)


# ---- 레이더 캐시 (원문·컨텍스트 미포함 요약만) ------------------------------
def _cache_load(c) -> dict:
    try:
        data = json.loads(db.get_meta(c, dd_config.META_RADAR_CACHE) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _cache_get(c, key: str) -> dict | None:
    data = _cache_load(c)
    ent = data.get(key)
    if not (isinstance(ent, dict) and isinstance(ent.get("radar"), dict)):
        return None
    ent["ts"] = time.time()
    db.set_meta(c, dd_config.META_RADAR_CACHE, json.dumps(data, ensure_ascii=False))
    return dict(ent["radar"])


def _cache_ts(val) -> float:
    if not isinstance(val, dict):
        return 0.0
    try:
        t = float(val.get("ts") or 0.0)
        return t if math.isfinite(t) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _cache_put(c, key: str, radar: dict):
    # 병렬 스레드 간 get→set 경합으로 엔트리가 유실돼도 재호출 1회 비용이라 허용한다(NN-7).
    data = _cache_load(c)
    data[key] = {"ts": time.time(), "radar": {k: radar[k] for k in _CACHE_FIELDS if k in radar}}
    if len(data) > RADAR_CACHE_MAX:
        keep = sorted(data.items(), key=lambda kv: -_cache_ts(kv[1]))[:RADAR_CACHE_MAX]
        data = dict(keep)
    db.set_meta(c, dd_config.META_RADAR_CACHE, json.dumps(data, ensure_ascii=False))


# ---- Hook 1: doc_review 사전 레이더 & Focus Lens ------------------------------
def on_review(*, c, card, plan, wt, raw_diff, changed_files, head, prompt,
              prompt_max, prompt_sf, template_name=None):
    """반환 (prompt, radar | None). 실패·비활성이면 원래 prompt 와 None."""
    try:
        return _on_review(c, card, plan, wt, raw_diff, changed_files, head, prompt,
                          prompt_max, prompt_sf, template_name)
    except Exception as e:  # noqa: BLE001 — fail-open
        _record_failure(c, _safe_key(card), "review", e)
        return prompt, None


def _safe_key(card):
    try:
        return card["key"]
    except Exception:  # noqa: BLE001
        return None


def _on_review(c, card, plan, wt, raw_diff, changed_files, head, prompt, prompt_max, prompt_sf, template_name):
    cfg = dd_config.snapshot(c)
    if not cfg["enabled"]:
        return prompt, None
    plan = plan if isinstance(plan, dict) else {}
    summary_only = bool(plan.get("summary_only"))
    if summary_only and not cfg["summary_radar_enabled"]:
        return prompt, None
    deps = _load_deps(c, card["key"])
    if deps is None:
        return prompt, None
    progress.update_card_progress(c, card["id"], {"phase": "lens", "phase_started_at": time.time()})
    t0 = time.monotonic()
    deadline = deps.client.Deadline(cfg["deadline_sec"])
    ctx = deps.context.build(wt, raw_diff, plan, changed_files)
    context_hash = hashlib.sha256(ctx["text"].encode("utf-8")).hexdigest()[:16]
    cache_key = f"{card['repo']}#{card['pr_number']}@{head}:{context_hash}"
    radar = _cache_get(c, cache_key)
    cached = radar is not None
    if not cached:
        try:
            res = deps.client.post_decisions(cfg, ctx["text"], deps.prompts.h2_questions(), deadline)
            radar = deps.prompts.parse_radar(res["response"])
        except Exception as e:  # noqa: BLE001 — DecisionError·파싱 실패 모두 fail-open
            _record_failure(c, card["key"], "review", e, deps.client)
            return prompt, None
        radar.update(model=cfg["model"], input_tokens=res["input_tokens"], elapsed_ms=res["elapsed_ms"])
        _cache_put(c, cache_key, radar)

    lens_injected = False
    if not summary_only and cfg["focus_lens_enabled"]:
        tpl = deps.prompts.read_template(deps.prompt_tpl.PROMPTS_DIR, template_name)
        new_prompt, ok = deps.prompts.inject_lens(
            prompt, tpl, prompt_max, prompt_sf, deps.prompts.build_focus_lens(radar))
        if ok:
            prompt, lens_injected = new_prompt, True
        else:
            _log_once_per_card(c, "doc_decision_lens_anchor_mismatch", card["key"],
                               {"template": str(template_name or "")[:80]})

    now = time.time()
    out = {
        "model": radar.get("model") or cfg["model"],
        "head_sha": head,
        "primary_risk": radar.get("primary_risk"),
        "contradiction_severity": radar.get("contradiction_severity"),
        "agent_readiness": radar.get("agent_readiness"),
        "testability": radar.get("testability"),
        "top3_axes": list(radar.get("top3_axes") or []),
        "lens_injected": lens_injected,
        "cached": cached,
        "truncated": bool(ctx["diff_truncated"] or ctx["truncated_files"]),
        "summary_only": summary_only,
        "elapsed_ms": int((time.monotonic() - t0) * 1000) if cached else int(radar.get("elapsed_ms") or 0),
        "input_tokens": int(radar.get("input_tokens") or 0),
        "ran_at": _now_iso(),
        "ran_at_ts": now,
    }
    db.log_event(c, "doc_decision_radar", card["key"], {
        "head": head, "primary_risk": out["primary_risk"],
        "top3": [a.get("key") for a in out["top3_axes"] if isinstance(a, dict)],
        "lens_injected": lens_injected, "cached": cached, "truncated": out["truncated"],
        "summary_only": summary_only, "elapsed_ms": out["elapsed_ms"], "input_tokens": out["input_tokens"],
        "context_hash": context_hash,
    })
    _set_last_status(c, "review", True)
    return prompt, out


# ---- Hook 2: doc_verify shadow 관측 ----------------------------------------
def on_verify(*, c, card, meta, wt, raw_diff, head, work_items):
    """반환: 병합할 `doc_decision_verify` 맵(같은 head 기존값 + 신규) 또는 None."""
    try:
        return _on_verify(c, card, meta, wt, raw_diff, head, work_items)
    except Exception as e:  # noqa: BLE001 — fail-open
        _record_failure(c, _safe_key(card), "verify", e)
        return None


def _row(f, key, default=None):
    try:
        return f[key] if key in f.keys() else default
    except Exception:  # noqa: BLE001 — dict·Row 모두 허용
        return f.get(key, default) if isinstance(f, dict) else default


def _has_prior_decision(c, f) -> bool:
    """이전 작성자 결정 이력. revalidate_finding 이 decision_* 컬럼을 지우므로 이력 테이블로 본다(NN-2)."""
    if _row(f, "decision_kind"):
        return True
    fid, fp = int(_row(f, "id")), str(_row(f, "fp") or "")
    if c.execute("SELECT 1 FROM pr_finding_dispositions WHERE finding_id=? LIMIT 1", (fid,)).fetchone():
        return True
    js = "CASE WHEN json_valid(detail) THEN json_extract(detail, ?) END"
    if fp and c.execute(
            f"SELECT 1 FROM events WHERE type='finding_closure' AND {js}=? AND {js} IN (?,?,?,?) LIMIT 1",
            ("$.fp", fp, "$.status", *DECIDED)).fetchone():
        return True
    return bool(c.execute(
        f"SELECT 1 FROM events WHERE type IN ('operator_author_decision', 'operator_non_blocking_deleted') "
        f"AND {js}=? LIMIT 1",
        ("$.finding_id", fid)).fetchone())


def _related_files(detail: dict) -> list[str]:
    rel = detail.get("related") if isinstance(detail, dict) else None
    out = []
    if isinstance(rel, list):
        for item in rel[:2]:
            if isinstance(item, dict) and str(item.get("file") or "").strip():
                out.append(str(item["file"]))
    return out


def _eligibility(c, f, detail, ctx, normalize) -> tuple[bool, bool, bool]:
    """(eligible_for_future_fast_reject, included_full_files_ok, truncated) — 6개 긍정형 조건 AND."""
    file = str(_row(f, "file") or "").strip()
    files = ([normalize(file)] if file else []) + [normalize(p) for p in _related_files(detail)]
    included = ctx["included_full_files"]
    files_ok = bool(file) and not file.startswith("<") and all(p and p in included for p in files)
    files_ok = files_ok and not ctx["diff_truncated"]
    truncated = bool(ctx["diff_truncated"]) or any(p in ctx["truncated_files"] for p in files)
    detail = detail if isinstance(detail, dict) else {}
    eligible = (
        str(_row(f, "severity") or "") != "blocking"
        and not str(_row(f, "comment_id") or "").strip()
        and not detail.get("reopened_from_resolved")
        and not detail.get("reopened_after_relax")
        and files_ok
        and not _has_prior_decision(c, f)
    )
    return eligible, files_ok, truncated


def _changed_files(meta, raw_diff, prdiff) -> tuple[dict, list]:
    plan = meta.get("doc_review_plan") if isinstance(meta, dict) else None
    plan = plan if isinstance(plan, dict) else {}
    changed = plan.get("changed_files")
    if not isinstance(changed, list) or not changed:
        changed = sorted(prdiff.file_diff_hashes(raw_diff or "").keys())
    return plan, [str(p) for p in changed]


def _on_verify(c, card, meta, wt, raw_diff, head, work_items):
    cfg = dd_config.snapshot(c)
    if not cfg["enabled"] or cfg["verify_mode"] != "shadow":
        return None
    deps = _load_deps(c, card["key"])
    if deps is None:
        return None
    existing = meta.get("doc_decision_verify") if isinstance(meta, dict) else None
    existing_same_head = {
        str(k): v for k, v in (existing.items() if isinstance(existing, dict) else ())
        if isinstance(v, dict) and v.get("head_sha") == head
    }
    items = [it for it in work_items if str(int(it["finding"]["id"])) not in existing_same_head]
    if not items:
        return None
    t0 = time.monotonic()
    deadline = deps.client.Deadline(cfg["deadline_sec"])
    plan, changed = _changed_files(meta, raw_diff, deps.prdiff)
    prefer = []
    for it in items:
        prefer.append(str(_row(it["finding"], "file") or ""))
        prefer.extend(_related_files(it.get("detail") or {}))
    ctx = deps.context.build(wt, raw_diff, plan, changed, prefer_files=prefer)
    normalize = deps.commenter.normalize_doc_path

    new_entries: dict = {}
    would: list[int] = []
    chunks = [items[i:i + MAX_BATCH_FINDINGS] for i in range(0, len(items), MAX_BATCH_FINDINGS)]
    chunks_done, tokens, error = 0, 0, ""
    for chunk in chunks:
        if deadline.remaining() <= 0:
            error = error or "deadline"
            break
        descs = []
        for it in chunk:
            f, detail = it["finding"], (it.get("detail") or {})
            descs.append({
                "id": int(_row(f, "id")), "file": _row(f, "file"), "line": _row(f, "line"),
                "severity": _row(f, "severity"), "title": _row(f, "title"),
                "category": detail.get("category"), "problem": detail.get("problem"),
                "evidence": detail.get("evidence"), "impact": detail.get("impact"),
                "required_decision": detail.get("required_decision"),
            })
        try:
            res = deps.client.post_decisions(cfg, ctx["text"], deps.prompts.h3_questions(descs), deadline)
        except Exception as e:  # noqa: BLE001 — 남은 청크는 생략하고 완료분만 반환
            error = _record_failure(c, card["key"], "verify", e, deps.client)
            break
        ans = deps.prompts.extract_answers(res["response"])
        tokens += int(res.get("input_tokens") or 0)
        now = time.time()
        for it in chunk:
            f, detail = it["finding"], (it.get("detail") or {})
            fid = int(_row(f, "id"))
            v = deps.prompts.parse_verdict(ans, fid)
            if (v["verdict"] == "unknown" and v["p_grounded"] is None
                    and v["p_false_alarm"] is None and v["agent_impact"] is None):
                error = error or "empty_answers"
                continue
            eligible, files_ok, truncated = _eligibility(c, f, detail, ctx, normalize)
            would_reject = bool(
                eligible and v["verdict"] == "reject_fp"
                and (v["p_rej"] or 0) >= FAST_REJECT_P_REJ
                and (v["p_false_alarm"] or 0) >= FAST_REJECT_P_FALSE_ALARM
            )
            if would_reject:
                would.append(fid)
            new_entries[str(fid)] = {
                "head_sha": head, "model": cfg["model"], "mode": "shadow", **v,
                "included_full_files_ok": files_ok,
                "eligible_for_future_fast_reject": eligible,
                "would_fast_reject": would_reject,
                "truncated": truncated,
                "elapsed_ms": int(res.get("elapsed_ms") or 0),
                "ran_at": _now_iso(), "ran_at_ts": now,
            }
        chunks_done += 1
    db.log_event(c, "doc_decision_verify_batch", card["key"], {
        "head": head, "pending": len(items), "count": len(new_entries),
        "chunks_done": chunks_done, "chunks_total": len(chunks),
        "would_fast_reject": would, "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "input_tokens": tokens, "diff_truncated": bool(ctx["diff_truncated"]),
        "error": error,
    })
    if not new_entries:
        return None
    if not error:
        _set_last_status(c, "verify", True)
    return {**existing_same_head, **new_entries}


# ---- Hook 3: 대시보드 카드 보강 -----------------------------------------------
def enrich_card(card_out, meta, card):
    """같은 head 의 레이더·검증 관측만 붙인다. `card` 는 sqlite3.Row — `.get` 금지(NN-4)."""
    try:
        head = card["head_sha"] or card_out.get("head_sha") or ""
        if not head or not isinstance(meta, dict):
            return
        radar = meta.get("doc_decision_radar")
        if isinstance(radar, dict) and radar.get("head_sha") == head:
            card_out["doc_decision_radar"] = {k: radar[k] for k in _RADAR_FIELDS if k in radar}
        verify = meta.get("doc_decision_verify")
        if isinstance(verify, dict):
            same = {str(k): {f: v[f] for f in _VERIFY_FIELDS if f in v}
                    for k, v in verify.items() if isinstance(v, dict) and v.get("head_sha") == head}
            if same:
                card_out["doc_decision_verify"] = same
    except Exception:  # noqa: BLE001 — 보드 폴링을 막지 않는다
        return


# ---- 대시보드 API -------------------------------------------------------------
def _public_state(c) -> dict:
    cfg = dd_config.snapshot(c)
    try:
        last = json.loads(db.get_meta(c, dd_config.META_LAST_STATUS) or "null")
    except (TypeError, ValueError):
        last = None
    if isinstance(last, dict):
        last = {"ts": last.get("ts") if isinstance(last.get("ts"), (int, float)) else None,
                "hook": str(last.get("hook") or "")[:20], "ok": bool(last.get("ok")),
                "error": str(last.get("error") or "")[:60]}
    else:
        last = None
    try:
        warned = float(db.get_meta(c, dd_config.META_AUTH_WARNED_AT) or 0) or None
    except (TypeError, ValueError):
        warned = None
    return {
        "ok": True,
        "enabled": bool(cfg["enabled_requested"]),
        "effective_enabled": bool(cfg["enabled"]),
        "ready": bool(cfg["ready"]),
        "reason": cfg["reason"],
        "verify_mode": cfg["verify_mode"],
        "verify_modes": list(dd_config.VERIFY_MODES),
        "backend": cfg["backend"],
        "model": cfg["model"],
        "vertex_location": cfg["vertex_location"],
        "vertex_project": dd_config.mask(cfg["vertex_project"]),
        "gcloud_account": dd_config.mask(cfg["gcloud_account"]),
        "gcloud_bin_configured": bool(cfg["gcloud_bin"]),
        "focus_lens_enabled": bool(cfg["focus_lens_enabled"]),
        "summary_radar_enabled": bool(cfg["summary_radar_enabled"]),
        "deadline_sec": cfg["deadline_sec"],
        "last_status": last,
        "auth_warned_at": warned,
    }


def handle_get() -> tuple[int, dict]:
    try:
        with db.connect() as c:
            return 200, _public_state(c)
    except Exception:  # noqa: BLE001
        return 500, {"ok": False, "error": "doc_decision_error"}


def handle_post(data) -> tuple[int, dict]:
    """허용 키: enabled(bool), verify_mode("off"|"shadow"). 그 밖은 400."""
    try:
        if not isinstance(data, dict) or not data:
            return 400, {"ok": False, "error": "invalid_payload"}
        if set(data) - {"enabled", "verify_mode"}:
            return 400, {"ok": False, "error": "unknown_key"}
        if "enabled" in data and not isinstance(data["enabled"], bool):
            return 400, {"ok": False, "error": "invalid_enabled"}
        if "verify_mode" in data and data["verify_mode"] not in dd_config.VERIFY_MODES:
            return 400, {"ok": False, "error": "invalid_verify_mode"}
        with db.connect() as c:
            if "enabled" in data:
                db.set_meta(c, dd_config.META_ENABLED, json.dumps(data["enabled"]))
            if "verify_mode" in data:
                db.set_meta(c, dd_config.META_VERIFY_MODE, json.dumps(data["verify_mode"]))
            return 200, _public_state(c)
    except Exception:  # noqa: BLE001
        return 500, {"ok": False, "error": "doc_decision_error"}
