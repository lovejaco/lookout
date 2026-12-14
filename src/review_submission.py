"""Explicit dashboard review decisions. A COMMENT never enters the approval queue."""
import hashlib
import json
import re
import uuid

from . import approver, comment_digest, db, ghclient, health, profiles, settings
from .config import CFG

STALE = "리뷰 상태나 본문이 변경되었습니다. 카드를 다시 열어 확인해 주세요."
UNKNOWN = "코멘트 전송 결과를 확인하지 못했습니다. 게시 결과 확인으로 GitHub 기록을 조회하세요."


def _error(reason):
    return {"ok": False, "reason": reason, "check_post": reason == UNKNOWN}


def _read(c, card_id):
    return c.execute("SELECT * FROM cards WHERE id=? AND kind='approve'", (card_id,)).fetchone()


def _meta(card):
    return json.loads(card["payload"] or "{}")


def _paused(c, policy):
    return (settings.is_post_paused(c) or CFG["dry_run_comments"]
            or policy.get("comment_policy", "global") in ("silent", "dry_run"))


def _hybrid_blockers(c, card, policy):
    if profiles.pipeline_of(card, policy) != "hybrid":
        return []
    return approver.current_blockers(c, card)


def _hold_response(c, card, held):
    foreign_count = db.open_foreign_blocking_findings_count(c, card["repo"], card["pr_number"])
    return {
        "ok": False,
        "held": True,
        "reason": approver.blocker_labels(held["blockers"], foreign_count),
        "review_restored": bool(held["review_restored"]),
    }


def _hold_options(c, card, digest_data):
    """Only the latest unresolved gap on this gate can supply a hold draft."""
    if card["status"] != "approve_blocked":
        return None
    data = digest_data or comment_digest.lookup(c, card_id=card["id"])
    d = data.get("digest") or {}
    result = d.get("result") or {}
    pg = result.get("pass_gap") or {}
    if (d.get("status") != "ready" or d.get("head_sha") != card["head_sha"]
            or d.get("card_id") != card["id"] or data.get("stale_activity")
            or result.get("mode") != "pass_gap" or pg.get("version") != comment_digest.PASS_GAP_PROMPT_VERSION
            or (pg.get("recommended_action") or {}).get("action") != "hold_and_recheck"):
        return None
    sig = health.get(c, card["repo"], card["pr_number"])
    if sig and sig["head_sha"] != card["head_sha"]:
        return None
    lens = _meta(card).get("gap_lens_resolution") or {}
    if (lens.get("status") == "cleared" and lens.get("digest_id")
            and lens["digest_id"] in (d["id"], pg.get("cleared_by_digest"))):
        return None
    issues = []
    for group in result.get("groups") or []:
        if group.get("gap_verdict") != "likely_missed_blocker":
            continue
        title = comment_digest._sanitize_output_text(group.get("plain_title"), 160)
        if not title:
            continue
        urls = (comment_digest._strict_pr_url(card["repo"], card["pr_number"], src.get("url"))
                for src in group.get("sources") or [])
        issues.append({"title": title, "url": next(filter(None, urls), "")})
    if not issues:
        return None
    author = _meta(card).get("author") or ""
    mention = f"@{author} " if re.fullmatch(r"[A-Za-z0-9-]{1,39}", author) else ""
    return {"digest_id": d["id"], "issues": issues,
            "intro": f"{mention}`{card['head_sha'][:10]}` 기준으로 아래 쟁점을 확인할 때까지 승인을 보류합니다."}


def _check_hold(c, card, hold, info):
    if not hold:
        return STALE
    row = c.execute("SELECT comments_total, reviews_total FROM pr_comment_digests WHERE id=?",
                    (hold["digest_id"],)).fetchone()
    for key in ("comments", "reviews"):
        count = (info.get(key) or {}).get("totalCount")
        if count is None or count != row[key + "_total"]:
            return "댓글 또는 리뷰 현황이 달라졌습니다. 간극을 다시 대조해 주세요."
    source = approver.gate_source_review(c, card)
    if not source or source["status"] != "archived" or c.execute(
        """SELECT 1 FROM cards WHERE kind='review' AND repo=? AND pr_number=?
           AND id>? AND status NOT IN ('archived','failed') LIMIT 1""",
        (card["repo"], card["pr_number"], source["id"]),
    ).fetchone():
        return STALE
    return None


def preview(c, card, *, digest_data=None):
    """Bind the user's decision to the exact gate, head and generated evidence."""
    meta = _meta(card)
    receipt = meta.get("review_comment_receipt")
    after = bool(receipt and not meta.get("approved_after_comment"))
    if card["status"] != "approve_blocked" and not (card["status"] == "done" and after):
        return None
    policy = profiles.policy_from_card(card)
    clean_card = dict(card, payload=json.dumps({**meta, "operator_approve_note": ""}))
    approve = approver.preview_approve_body(c, clean_card)
    _, newline, rest = approve.partition("\n")
    comment = "" if after else "검토한 범위에서 차단할 문제는 발견하지 못했습니다." + newline + rest
    has_blockers = bool(_hybrid_blockers(c, card, policy))
    hold = _hold_options(c, card, digest_data)
    frozen = [card["id"], card["status"], card["head_sha"], meta.get("review_card_id"),
              meta.get("deferred_finding_ids"), comment, approve, after, hold, CFG["dry_run_approve"],
              has_blockers]
    return {
        "revision": hashlib.sha256(json.dumps(frozen).encode()).hexdigest(),
        "hold": hold, "comment": comment, "approve": approve, "after_comment": after,
        "comment_disabled": _paused(c, policy) or (has_blockers and not hold),
        "approval_dry_run": bool(CFG["dry_run_approve"]),
        "can_approve": bool(policy.get("approval_allowed") and not settings.is_post_paused(c)
                            and not (after and CFG["dry_run_approve"])),
    }


def _complete(c, card, pending, review):
    if (not isinstance(review, dict) or review.get("state") != "COMMENTED"
            or review.get("commit_id") != card["head_sha"] or not review.get("id")
            or pending["marker"] not in (review.get("body") or "")):
        return _error(UNKNOWN)
    url = review.get("html_url") or ""
    with db.immediate_tx(c):
        fresh = _read(c, card["id"])
        if (not fresh or fresh["status"] != "review_posting"
                or (_meta(fresh).get("pending_review_comment") or {}).get("marker") != pending["marker"]):
            return _error(STALE)
        for finding in pending["findings"]:
            if not approver._mark_deferred_row(c, finding, url or "posted"):
                db.log_event(c, "deferred_row_changed_during_send", card["key"], {"id": finding["id"]})
        receipt = {"id": review["id"], "url": url, "body": pending["body"], "ts": db.now(),
                   "already_approved": pending["already_approved"]}
        if pending.get("hold_digest_id"):
            receipt["digest_id"] = pending["hold_digest_id"]
            src = approver.gate_source_review(c, fresh)
            restored = approver._revive_review_for_blockers(c, src, fresh["head_sha"], db.now())
            db.merge_payload(c, fresh["id"], {"pending_review_comment": None, "hold_receipt": receipt})
            db.gate(c, fresh, "archived", blocked=1, event="review_hold_done",
                    detail={"digest_id": receipt["digest_id"], "url": url, "restored": restored})
            if src:
                db.log_event(c, "review_hold_posted", src["key"], receipt)
            return {"ok": True, "mode": "hold", "url": url}
        db.merge_payload(c, card["id"], {"review_comment_receipt": receipt, "pending_review_comment": None,
                                         "operator_approve_note": "", "deferred_large_notice": "",
                                         "approved_after_comment": False})
        db.gate(c, fresh, "done", blocked=0, event="review_comment_done",
                detail={"head": card["head_sha"], "review_id": review["id"], "url": url})
        approver._archive_older_done_cards(c, card["repo"], card["pr_number"], card["id"])
    return {"ok": True, "mode": "comment", "url": url}


def _recover(c, card, reset):
    pending = _meta(card).get("pending_review_comment")
    if card["status"] != "review_posting" or not pending:
        return _error(STALE)
    review = ghclient.find_review_comment(card["repo"], card["pr_number"], card["head_sha"], pending["marker"])
    if review:
        return _complete(c, card, pending, review)
    if not reset:
        return {"ok": False, "not_found": True, "reason": "GitHub에서 이 코멘트를 아직 찾지 못했습니다."}
    with db.immediate_tx(c):
        if not db.gate(c, card, "approve_blocked", blocked=1, event="review_comment_reset"):
            return _error(STALE)
        db.merge_payload(c, card["id"], {"pending_review_comment": None})
    return {"ok": True, "mode": "reset"}


def submit(c, card_id, data):
    action = data.get("action")
    if action not in ("review_hold", "review_comment", "review_approve", "review_check", "review_reset"):
        return _error(STALE)
    with approver._approve_lock():
        card = _read(c, card_id)
        if not card or not card["head_sha"] or data.get("head_sha") != card["head_sha"]:
            return _error(STALE)
        if action in ("review_check", "review_reset"):
            return _recover(c, card, action == "review_reset")
        raw_note = data.get("note")
        if raw_note is None:
            raw_note = ""
        if not isinstance(raw_note, str):
            return _error("추가 문구는 문자열이어야 합니다.")
        note = approver.sanitize_approve_note(raw_note)
        holding = action == "review_hold"
        if not holding and (data.get("confirm_hold") or data.get("body")):
            return _error(STALE)
        if holding:
            body = data.get("body")
            if (data.get("confirm_hold") is not True or data.get("confirm_approval") or not isinstance(body, str)
                    or not body.strip() or len(body) > 4000 or "<!--" in body
                    or comment_digest.redact_secrets(body) != body):
                return _error("보류 본문을 확인하세요. 1~4,000자이며 HTML 주석이나 비밀정보는 포함할 수 없습니다.")
            body = body.strip()
        if action in ("review_comment", "review_hold"):
            if card["status"] != "approve_blocked" or raw_note:
                return _error(STALE)
            policy = profiles.policy_from_card(card)
            if _paused(c, policy):
                return _error("코멘트 게시가 비활성화되어 있습니다.")
            if not holding and _hybrid_blockers(c, card, policy):
                return _error("미해결 차단 사유가 있어 게시할 수 없습니다. 리뷰 상세를 확인하세요.")
            repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
            prior = ghclient.my_approved(repo, pr, head)
            info = (ghclient.pr_states([(repo, pr)]).get((repo, pr)) or {}
                    if holding else ghclient.pr_view(repo, pr, timeout=15))
            if info.get("state") != "OPEN" or info.get("headRefOid") != head or info.get("isDraft"):
                return _error("PR이 닫혔거나 초안 또는 다른 커밋으로 바뀌었습니다.")
        else:
            if data.get("confirm_approval") is not True:
                return _error("GitHub 승인 의사를 확인하세요.")
            policy = profiles.policy_from_card(card)
            if not policy.get("approval_allowed") or settings.is_post_paused(c):
                return _error("저장소 정책 또는 게시 일시 정지 상태를 확인하세요.")
            if card["status"] == "approve_blocked":
                held = approver.hold_unblock_if_blocked(c, card)
                if held["blockers"]:
                    return _hold_response(c, card, held)
        hold_after_tx = None
        with db.immediate_tx(c):
            fresh = _read(c, card_id)
            if not fresh or fresh["status"] != card["status"] or fresh["head_sha"] != card["head_sha"]:
                return _error(STALE)
            policy = profiles.policy_from_card(fresh)
            if not policy.get("approval_allowed") or settings.is_post_paused(c):
                return _error("저장소 정책 또는 게시 일시 정지 상태를 확인하세요.")
            view = preview(c, fresh)
            if not view:
                return _error(STALE)
            blockers = _hybrid_blockers(c, fresh, policy)
            if blockers and not holding:
                if action == "review_approve" and fresh["status"] == "approve_blocked":
                    hold_after_tx = fresh
                else:
                    return _error("미해결 차단 사유가 있어 게시할 수 없습니다. 리뷰 상세를 확인하세요.")
            if hold_after_tx is None:
                if data.get("revision") != view["revision"]:
                    return _error(STALE)
                if holding:
                    err = _check_hold(c, fresh, view["hold"], info)
                    if err:
                        return _error(err)
                if action == "review_approve":
                    if data.get("confirm_approval") is not True or not view["can_approve"]:
                        return _error("GitHub 승인 의사를 확인하세요.")
                    if not db.gate(c, fresh, "approving", blocked=0, event="operator_unblock"):
                        return _error(STALE)
                    db.merge_payload(c, card_id, {"operator_approve_note": note})
                    return {"ok": True, "mode": "approve"}
                if view["after_comment"] or view["comment_disabled"]:
                    return _error(STALE)
                findings = approver._deferred_non_blocking_findings(c, repo, pr, head, _meta(fresh)) \
                    if not holding and profiles.pipeline_of(fresh, policy) == "hybrid" else []
                pending = {"marker": f"<!-- lookout:review-comment:{uuid.uuid4().hex} -->",
                           "body": body if holding else view["comment"],
                           "hold_digest_id": view["hold"]["digest_id"] if holding else None,
                           "already_approved": prior,
                           "findings": [{k: row[k] for k in ("id", "card_id", "status", "comment_id", "updated_at")}
                                        for row in findings]}
                if not db.gate(c, fresh, "review_posting", blocked=1, event="review_comment_started"):
                    return _error(STALE)
                db.merge_payload(c, card_id, {"pending_review_comment": pending})
        if hold_after_tx is not None:
            held = approver.hold_unblock_if_blocked(c, hold_after_tx)
            if held["blockers"]:
                return _hold_response(c, hold_after_tx, held)
            return _error(STALE)
        # No database transaction spans the POST. A crash leaves a recoverable, non-approvable card.
        try:
            review = ghclient.pr_review_comment(repo, pr, pending["body"] + "\n\n" + pending["marker"], head)
        except Exception:
            return _error(UNKNOWN)
        return _complete(c, card, pending, review)
