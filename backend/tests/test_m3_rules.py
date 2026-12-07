"""M3 acceptance: rule matching matrix, closed action enum, dry-run zero
mutations, live execution, send-path absence."""

import json
import pathlib

import pytest
import respx

from app.models import Email, Rule
from app.services import rules as rules_engine
from tests.test_m1_gmail import CLIENT_SECRET_JSON, b64url, gmail_message, make_token
from tests.test_m2_classification import CHAT_URL, llm_response

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"


def email_with(classification_id=None, confidence=None, sender="a@b.com", **kw):
    return Email(gmail_message_id=kw.pop("mid", "x1"), sender=sender,
                 classification_id=classification_id, confidence=confidence,
                 status="classified", **kw)


def rule_with(**kw):
    defaults = dict(id=1, name="r", enabled=True, priority=100,
                    match_category_id=None, match_min_confidence=0.0,
                    match_sender_pattern=None, dry_run=True,
                    actions=[{"type": "mark_read"}], stop_processing=True)
    defaults.update(kw)
    return Rule(**defaults)


# ── Matching matrix (unit) ───────────────────────────────────────────────────

class TestRuleMatching:
    def test_category_gate(self):
        rule = rule_with(match_category_id=7)
        assert rules_engine.rule_matches(rule, email_with(classification_id=7,
                                                          confidence=0.9))
        assert not rules_engine.rule_matches(rule, email_with(classification_id=8,
                                                              confidence=0.9))
        assert not rules_engine.rule_matches(rule, email_with(classification_id=None,
                                                              confidence=0.9))

    def test_no_category_matches_any(self):
        rule = rule_with(match_category_id=None)
        assert rules_engine.rule_matches(rule, email_with(classification_id=42,
                                                          confidence=0.5))
        assert rules_engine.rule_matches(rule, email_with(classification_id=None,
                                                          confidence=0.5))

    def test_confidence_gate(self):
        rule = rule_with(match_min_confidence=0.8)
        assert rules_engine.rule_matches(rule, email_with(confidence=0.8))
        assert not rules_engine.rule_matches(rule, email_with(confidence=0.79))
        assert not rules_engine.rule_matches(rule, email_with(confidence=None))

    def test_sender_gate(self):
        rule = rule_with(match_sender_pattern="*@spam.io")
        assert rules_engine.rule_matches(rule, email_with(sender="X <x@spam.io>",
                                                          confidence=1.0))
        assert not rules_engine.rule_matches(rule, email_with(sender="x@ok.io",
                                                              confidence=1.0))

    def test_disabled_never_matches(self):
        rule = rule_with(enabled=False)
        assert not rules_engine.rule_matches(rule, email_with(confidence=1.0))

    def test_priority_and_stop_processing(self):
        first = rule_with(id=1, priority=10, actions=[{"type": "mark_read"}],
                          stop_processing=True)
        second = rule_with(id=2, priority=20, actions=[{"type": "archive"}])
        email = email_with(confidence=0.9)
        planned = rules_engine.evaluate_rules([second, first], email)
        assert [(r.id, a["type"]) for r, a in planned] == [(1, "mark_read")]

    def test_fallthrough_when_stop_false(self):
        first = rule_with(id=1, priority=10, actions=[{"type": "mark_read"}],
                          stop_processing=False)
        second = rule_with(id=2, priority=20, actions=[{"type": "archive"}])
        planned = rules_engine.evaluate_rules([first, second], email_with(confidence=0.9))
        assert [(r.id, a["type"]) for r, a in planned] == [(1, "mark_read"),
                                                           (2, "archive")]

    def test_non_matching_skipped_in_order(self):
        gated = rule_with(id=1, priority=10, match_min_confidence=0.99)
        catchall = rule_with(id=2, priority=20, actions=[{"type": "archive"}])
        planned = rules_engine.evaluate_rules([gated, catchall],
                                              email_with(confidence=0.5))
        assert [r.id for r, _ in planned] == [2]

    def test_no_rule_matched_means_no_actions(self):
        rule = rule_with(match_min_confidence=0.99)
        assert rules_engine.evaluate_rules([rule], email_with(confidence=0.1)) == []


class TestDefaultRule:
    def test_default_fires_only_on_fallthrough(self):
        gated = rule_with(id=1, priority=10, match_min_confidence=0.99,
                          actions=[{"type": "mark_read"}])
        default = rule_with(id=2, is_default=True, actions=[{"type": "archive"}])
        # nothing matches the gated rule -> default fires
        planned = rules_engine.evaluate_rules([gated, default],
                                              email_with(confidence=0.1))
        assert [(r.id, a["type"]) for r, a in planned] == [(2, "archive")]
        # gated rule matches -> default suppressed
        planned = rules_engine.evaluate_rules([gated, default],
                                              email_with(confidence=1.0))
        assert [(r.id, a["type"]) for r, a in planned] == [(1, "mark_read")]

    def test_default_with_no_actions_is_noop(self):
        default = rule_with(id=2, is_default=True, actions=[])
        assert rules_engine.evaluate_rules([default], email_with(confidence=0.5)) == []

    def test_default_evaluated_last_regardless_of_priority(self):
        default = rule_with(id=1, priority=1, is_default=True,
                            actions=[{"type": "archive"}])
        normal = rule_with(id=2, priority=100, actions=[{"type": "mark_read"}])
        planned = rules_engine.evaluate_rules([default, normal],
                                              email_with(confidence=0.9))
        assert [(r.id, a["type"]) for r, a in planned] == [(2, "mark_read")]


def test_default_rule_seeded_and_protected(auth_client):
    rules = auth_client.get("/api/v1/rules").json()
    assert rules[-1]["is_default"] is True
    default = rules[-1]
    assert default["name"] == "Default" and default["actions"] == []
    # cannot delete, and cannot edit through the generic endpoint
    assert auth_client.delete(f"/api/v1/rules/{default['id']}").status_code == 400
    assert auth_client.put(f"/api/v1/rules/{default['id']}", json={
        "name": "x", "actions": [{"type": "mark_read"}]}).status_code == 400


def test_default_rule_edit_action(auth_client):
    default = auth_client.get("/api/v1/rules").json()[-1]
    resp = auth_client.put(f"/api/v1/rules/{default['id']}/default", json={
        "enabled": True, "dry_run": True, "stop_processing": True,
        "actions": [{"type": "archive"}]})
    assert resp.status_code == 200
    assert resp.json()["actions"][0]["type"] == "archive"
    # empty actions are accepted (reset to no-op)
    resp = auth_client.put(f"/api/v1/rules/{default['id']}/default", json={
        "enabled": True, "dry_run": True, "stop_processing": True, "actions": []})
    assert resp.status_code == 200 and resp.json()["actions"] == []


def test_reapply_dry_rule_records_actions(auth_client, db_session):
    from app.models import EmailAction
    rule = auth_client.post("/api/v1/rules", json={
        "name": "R", "match_sender_pattern": "*@spam.io",
        "actions": [{"type": "mark_read"}]}).json()
    db_session.add(email_with(mid="e1", sender="x@spam.io", confidence=0.9))
    db_session.add(email_with(mid="e2", sender="y@ok.io", confidence=0.9))
    db_session.commit()

    body = auth_client.post(f"/api/v1/rules/{rule['id']}/reapply").json()
    assert body["matched"] == 1 and body["applied"] == 0  # dry -> recorded only
    acts = db_session.query(EmailAction).filter_by(rule_id=rule["id"]).all()
    assert len(acts) == 1
    assert acts[0].dry_run is True and acts[0].executed is False

    # reapply again is idempotent: the prior action is cleared and re-recorded
    auth_client.post(f"/api/v1/rules/{rule['id']}/reapply")
    db_session.expire_all()
    assert db_session.query(EmailAction).filter_by(rule_id=rule["id"]).count() == 1


# ── Action enum is closed ────────────────────────────────────────────────────

def test_action_enum_closed_set(auth_client):
    for bad in ["send", "reply", "forward", "draft", "delete", "permanent_delete"]:
        resp = auth_client.post("/api/v1/rules", json={
            "name": "evil", "actions": [{"type": bad}]})
        assert resp.status_code == 422, f"action {bad!r} must be rejected"
    resp = auth_client.post("/api/v1/rules", json={
        "name": "bad-params", "actions": [{"type": "remove_label"}]})
    assert resp.status_code == 422  # remove_label requires label_id


def test_no_send_capable_code_paths():
    """Spec M3 accept: grep for absence of send/draft Gmail usage."""
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for path in app_dir.rglob("*.py"):
        text = path.read_text()
        for needle in ["messages/send", "/drafts", "messages.send", "drafts.create",
                       "messages/import", "messages/insert", "users.drafts"]:
            if needle in text:
                offenders.append(f"{path.name}: {needle}")
    assert offenders == []


# ── Pipeline integration ─────────────────────────────────────────────────────

@pytest.fixture()
def pipeline(auth_client, db_session):
    """Connected Gmail + 1 category + pending email + full-message mock data."""
    from app.services import gmail, settings_service

    settings_service.set_setting(db_session, "gmail_client_secret_json",
                                 CLIENT_SECRET_JSON)
    gmail.save_token(db_session, make_token(), email="me@gmail.test")
    db_session.commit()

    cat = auth_client.post("/api/v1/categories", json={
        "name": "MarketNews", "criteria_md": "Market stuff."}).json()

    from app.models import Label
    label = Label(name="MailTriage/MarketNews")
    db_session.add(label)
    db_session.add(Email(gmail_message_id="m1", sender="Brew <crew@brew.com>",
                         sender_domain="brew.com", subject="Stocks slide",
                         snippet="Futures fell", status="pending"))
    db_session.commit()
    full = gmail_message("m1")
    full["payload"]["parts"] = [
        {"mimeType": "text/plain", "body": {"data": b64url("Body.")}}]
    return {"category": cat, "label_id": label.id, "full": full}


def classify_ok(category="MarketNews", confidence=0.9):
    return llm_response({"category": category, "confidence": confidence,
                         "rationale": "r", "summary": ""})


@respx.mock
def test_dry_run_records_actions_no_gmail_mutation(auth_client, db_session, pipeline):
    auth_client.post("/api/v1/rules", json={
        "name": "label+archive", "match_category_id": pipeline["category"]["id"],
        "match_min_confidence": 0.8,
        "actions": [{"type": "add_label", "label_id": pipeline["label_id"]},
                    {"type": "mark_read"}, {"type": "archive"}]})

    respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    modify = respx.post(f"{GMAIL_API}/messages/m1/modify")
    trash = respx.post(f"{GMAIL_API}/messages/m1/trash")
    labels = respx.get(f"{GMAIL_API}/labels")

    resp = auth_client.post("/api/v1/classify/run-now")
    assert resp.json()["actioned"] == 1

    # ZERO Gmail mutations in dry-run
    assert modify.call_count == 0
    assert trash.call_count == 0
    assert labels.call_count == 0

    from app.models import EmailAction
    actions = db_session.query(EmailAction).all()
    assert [a.action_type for a in actions] == ["add_label", "mark_read", "archive"]
    assert all(a.dry_run and not a.executed for a in actions)
    email = db_session.query(Email).one()
    assert email.status == "actioned"
    assert email.dry_run is True


@respx.mock
def test_live_mode_executes_label_read_archive(auth_client, db_session, pipeline):
    auth_client.post("/api/v1/rules", json={
        "name": "label+read+archive", "match_category_id": pipeline["category"]["id"],
        "dry_run": False,
        "actions": [{"type": "add_label", "label_id": pipeline["label_id"]},
                    {"type": "mark_read"}, {"type": "archive"}]})

    respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    respx.get(f"{GMAIL_API}/labels").respond(200, json={"labels": [
        {"id": "Label_1", "name": "Other"}]})
    create_label = respx.post(f"{GMAIL_API}/labels").respond(200, json={
        "id": "Label_2", "name": "MailTriage/MarketNews"})
    modify = respx.post(f"{GMAIL_API}/messages/m1/modify").respond(200, json={})

    auth_client.post("/api/v1/classify/run-now")

    assert create_label.called  # label auto-created
    assert modify.call_count == 1  # batched into one modify call
    payload = json.loads(modify.calls[0].request.content)
    assert payload["addLabelIds"] == ["Label_2"]
    assert sorted(payload["removeLabelIds"]) == ["INBOX", "UNREAD"]

    from app.models import EmailAction
    actions = db_session.query(EmailAction).all()
    assert all(a.executed and not a.dry_run for a in actions)
    assert db_session.query(Email).one().status == "actioned"


@respx.mock
def test_reapply_live_rule_executes_on_backlog(auth_client, db_session, pipeline):
    rule = auth_client.post("/api/v1/rules", json={
        "name": "live read", "match_sender_pattern": "*@brew.com",
        "dry_run": False, "actions": [{"type": "mark_read"}]}).json()
    email = db_session.query(Email).filter_by(gmail_message_id="m1").one()
    email.status, email.confidence = "classified", 0.9
    db_session.commit()

    modify = respx.post(f"{GMAIL_API}/messages/m1/modify").respond(200, json={})
    body = auth_client.post(f"/api/v1/rules/{rule['id']}/reapply").json()
    assert body["matched"] == 1 and body["applied"] == 1
    assert modify.call_count == 1
    assert json.loads(modify.calls[0].request.content)["removeLabelIds"] == ["UNREAD"]
    db_session.expire_all()
    assert db_session.query(Email).filter_by(
        gmail_message_id="m1").one().status == "actioned"


@respx.mock
def test_live_mode_trash(auth_client, db_session, pipeline):
    auth_client.post("/api/v1/rules", json={
        "name": "trash spam", "match_category_id": pipeline["category"]["id"],
        "dry_run": False, "actions": [{"type": "trash"}]})

    respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    trash = respx.post(f"{GMAIL_API}/messages/m1/trash").respond(200, json={})

    auth_client.post("/api/v1/classify/run-now")
    assert trash.call_count == 1


@respx.mock
def test_hard_rule_bypasses_llm(auth_client, db_session, pipeline):
    auth_client.post("/api/v1/rules", json={
        "name": "hard: brew", "match_sender_pattern": "*@brew.com",
        "actions": [{"type": "mark_read"}]})
    chat = respx.post(CHAT_URL)

    resp = auth_client.post("/api/v1/classify/run-now")
    assert resp.json()["classified"] == 1
    assert chat.call_count == 0  # LLM bypassed

    email = db_session.query(Email).one()
    assert email.confidence == 1.0
    assert "hard rule" in email.rationale
    assert email.status == "actioned"


@respx.mock
def test_action_failure_recorded_not_executed(auth_client, db_session, pipeline):
    from app.services import gmail as gmail_mod
    auth_client.post("/api/v1/rules", json={
        "name": "archive", "dry_run": False, "actions": [{"type": "archive"}]})

    respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    respx.post(f"{GMAIL_API}/messages/m1/modify").respond(403, json={"error": "nope"})

    auth_client.post("/api/v1/classify/run-now")

    from app.models import EmailAction
    action = db_session.query(EmailAction).one()
    assert action.executed is False
    assert action.error is not None
    assert gmail_mod is not None


# ── Rules CRUD/reorder ───────────────────────────────────────────────────────

def test_rules_crud_and_reorder(auth_client, db_session):
    r1 = auth_client.post("/api/v1/rules", json={
        "name": "A", "priority": 10, "actions": [{"type": "mark_read"}]}).json()
    r2 = auth_client.post("/api/v1/rules", json={
        "name": "B", "priority": 20, "actions": [{"type": "archive"}],
        "match_min_confidence": 0.5}).json()

    listed = auth_client.get("/api/v1/rules").json()
    # The seeded catch-all default is always returned last; ignore it here.
    assert [r["name"] for r in listed if not r["is_default"]] == ["A", "B"]
    assert listed[-1]["is_default"] is True

    reordered = auth_client.post("/api/v1/rules/reorder", json={
        "ordered_ids": [r2["id"], r1["id"]]}).json()
    assert [r["name"] for r in reordered if not r["is_default"]] == ["B", "A"]

    assert auth_client.delete(f"/api/v1/rules/{r1['id']}").status_code == 200
    remaining = auth_client.get("/api/v1/rules").json()
    assert [r["name"] for r in remaining if not r["is_default"]] == ["B"]


# ── Per-rule dry-run: mixed mode + apply-planned ─────────────────────────────

@respx.mock
def test_mixed_live_and_dry_rules_on_one_email(auth_client, db_session, pipeline):
    auth_client.post("/api/v1/rules", json={
        "name": "live read", "match_category_id": pipeline["category"]["id"],
        "dry_run": False, "stop_processing": False,
        "actions": [{"type": "mark_read"}]})
    auth_client.post("/api/v1/rules", json={
        "name": "dry archive", "match_category_id": pipeline["category"]["id"],
        "priority": 200, "actions": [{"type": "archive"}]})

    respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    modify = respx.post(f"{GMAIL_API}/messages/m1/modify").respond(200, json={})

    auth_client.post("/api/v1/classify/run-now")

    # Live rule executed (mark_read only); dry rule only recorded.
    payload = json.loads(modify.calls[0].request.content)
    assert payload["removeLabelIds"] == ["UNREAD"]

    from app.models import EmailAction
    actions = {a.action_type: a for a in db_session.query(EmailAction).all()}
    assert actions["mark_read"].executed and not actions["mark_read"].dry_run
    assert not actions["archive"].executed and actions["archive"].dry_run
    email = db_session.query(Email).one()
    assert email.dry_run is False  # something ran live


@pytest.fixture()
def dry_planned(auth_client, db_session, pipeline):
    """A dry rule that has recorded plans for one classified email."""
    rule = auth_client.post("/api/v1/rules", json={
        "name": "graduate me", "match_category_id": pipeline["category"]["id"],
        "actions": [{"type": "add_label", "label_id": pipeline["label_id"]},
                    {"type": "mark_read"}]}).json()
    with respx.mock:
        respx.get(f"{GMAIL_API}/messages/m1").respond(200, json=pipeline["full"])
        respx.post(CHAT_URL).mock(return_value=classify_ok())
        auth_client.post("/api/v1/classify/run-now")
    return rule


def test_pending_planned_surfaced(auth_client, db_session, dry_planned):
    rules = auth_client.get("/api/v1/rules").json()
    assert rules[0]["dry_run"] is True
    assert rules[0]["pending_planned"] == 2


def test_apply_planned_requires_live_rule(auth_client, dry_planned):
    resp = auth_client.post(f"/api/v1/rules/{dry_planned['id']}/apply-planned")
    assert resp.status_code == 409
    assert "dry-run" in resp.json()["detail"]


@respx.mock
def test_apply_planned_executes_recorded_plans(auth_client, db_session, dry_planned):
    # Graduate the rule to live.
    auth_client.put(f"/api/v1/rules/{dry_planned['id']}", json={
        **{k: dry_planned[k] for k in
           ["name", "enabled", "priority", "match_category_id",
            "match_min_confidence", "match_sender_pattern", "actions",
            "stop_processing"]},
        "dry_run": False})

    respx.get(f"{GMAIL_API}/labels").respond(200, json={"labels": [
        {"id": "Label_7", "name": "MailTriage/MarketNews"}]})
    modify = respx.post(f"{GMAIL_API}/messages/m1/modify").respond(200, json={})

    resp = auth_client.post(f"/api/v1/rules/{dry_planned['id']}/apply-planned")
    assert resp.status_code == 200
    assert resp.json() == {"applied": 2, "failed": 0, "emails": 1}

    payload = json.loads(modify.calls[0].request.content)
    assert payload["addLabelIds"] == ["Label_7"]
    assert payload["removeLabelIds"] == ["UNREAD"]

    from app.models import EmailAction
    db_session.expire_all()
    actions = db_session.query(EmailAction).all()
    assert all(a.executed and not a.dry_run and a.executed_at for a in actions)
    assert db_session.query(Email).one().dry_run is False

    # Idempotent: nothing left to apply.
    resp = auth_client.post(f"/api/v1/rules/{dry_planned['id']}/apply-planned")
    assert resp.json() == {"applied": 0, "failed": 0, "emails": 0}
    assert auth_client.get("/api/v1/rules").json()[0]["pending_planned"] == 0


@respx.mock
def test_apply_planned_records_failure_and_continues(auth_client, db_session,
                                                     dry_planned, pipeline):
    # Second email with plans from the same rule.
    db_session.add(Email(gmail_message_id="m2", sender="Brew <crew@brew.com>",
                         sender_domain="brew.com", subject="s2", snippet="x",
                         status="pending"))
    db_session.commit()
    full2 = gmail_message("m2")
    full2["payload"]["parts"] = pipeline["full"]["payload"]["parts"]
    respx.get(f"{GMAIL_API}/messages/m2").respond(200, json=full2)
    respx.post(CHAT_URL).mock(return_value=classify_ok())
    auth_client.post("/api/v1/classify/run-now")

    auth_client.put(f"/api/v1/rules/{dry_planned['id']}", json={
        **{k: dry_planned[k] for k in
           ["name", "enabled", "priority", "match_category_id",
            "match_min_confidence", "match_sender_pattern", "actions",
            "stop_processing"]},
        "dry_run": False})

    respx.get(f"{GMAIL_API}/labels").respond(200, json={"labels": [
        {"id": "Label_7", "name": "MailTriage/MarketNews"}]})
    respx.post(f"{GMAIL_API}/messages/m1/modify").respond(403, json={"error": "no"})
    respx.post(f"{GMAIL_API}/messages/m2/modify").respond(200, json={})

    resp = auth_client.post(f"/api/v1/rules/{dry_planned['id']}/apply-planned").json()
    assert resp == {"applied": 2, "failed": 2, "emails": 2}

    from app.models import EmailAction
    db_session.expire_all()
    by_email = {}
    for a in db_session.query(EmailAction).all():
        by_email.setdefault(a.email_id, []).append(a)
    emails = {e.gmail_message_id: e.id for e in db_session.query(Email).all()}
    assert all(a.error for a in by_email[emails["m1"]])       # failed, kept pending
    assert all(not a.executed for a in by_email[emails["m1"]])
    assert all(a.executed for a in by_email[emails["m2"]])    # succeeded


# ── Confidence-gated misses are reported, not silent ─────────────────────────

class TestBlockedByConfidence:
    def test_reports_rule_missed_only_on_confidence(self):
        rule = rule_with(id=6, match_category_id=5, match_min_confidence=0.8)
        email = email_with(classification_id=5, confidence=0.72)
        assert rules_engine.rule_blocked_by_confidence([rule], email) is rule

    def test_none_when_another_rule_matched(self):
        gated = rule_with(id=1, priority=10, match_category_id=5,
                          match_min_confidence=0.8)
        other = rule_with(id=2, priority=20, match_category_id=None)
        email = email_with(classification_id=5, confidence=0.72)
        assert rules_engine.rule_blocked_by_confidence([gated, other], email) is None

    def test_none_when_category_differs_or_rule_disabled(self):
        email = email_with(classification_id=5, confidence=0.72)
        other_cat = rule_with(match_category_id=6, match_min_confidence=0.8)
        disabled = rule_with(match_category_id=5, match_min_confidence=0.8, enabled=False)
        assert rules_engine.rule_blocked_by_confidence([other_cat, disabled], email) is None

    def test_default_rule_ignored(self):
        gated = rule_with(id=1, match_category_id=5, match_min_confidence=0.8)
        default = rule_with(id=2, is_default=True, match_min_confidence=0.0,
                            actions=[{"type": "archive"}])
        email = email_with(classification_id=5, confidence=0.72)
        assert rules_engine.rule_blocked_by_confidence([gated, default], email) is gated


async def test_below_confidence_miss_is_audited(client, db_session):
    from app.models import AuditLog, Category
    cat = Category(name="Ads-lowc", criteria_md="ads")
    db_session.add(cat)
    db_session.flush()
    email = email_with(mid="lowc", classification_id=cat.id, confidence=0.72)
    db_session.add(email)
    db_session.commit()
    rule = rule_with(id=6, match_category_id=cat.id, match_min_confidence=0.8, dry_run=False)

    assert await rules_engine.apply_rules_to_email(db_session, None, email, [rule]) == 0
    assert email.status == "classified"
    events = db_session.query(AuditLog).filter_by(event_type="rule_below_confidence").all()
    assert len(events) == 1
    assert events[0].payload == {"email_id": email.id, "rule_id": 6,
                                 "confidence": 0.72, "threshold": 0.8}


async def test_below_confidence_reporting_can_be_suppressed(client, db_session):
    from app.models import AuditLog, Category
    cat = Category(name="Ads-lowc2", criteria_md="ads")
    db_session.add(cat)
    db_session.flush()
    email = email_with(mid="lowc2", classification_id=cat.id, confidence=0.72)
    db_session.add(email)
    db_session.commit()
    rule = rule_with(id=6, match_category_id=cat.id, match_min_confidence=0.8)

    await rules_engine.apply_rules_to_email(db_session, None, email, [rule],
                                            report_below_confidence=False)
    assert db_session.query(AuditLog).filter_by(
        event_type="rule_below_confidence").count() == 0
