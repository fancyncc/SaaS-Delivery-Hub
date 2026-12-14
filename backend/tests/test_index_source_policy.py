"""Admission and content policy contracts independent of vector infrastructure."""
import pytest

from backend.index_content_policy import prepare_text
from backend.retrieval_source_policy import (
    ATTACHMENT,
    HISTORY,
    KNOWLEDGE,
    PolicyDenied,
    SourceScope,
    authorize_origin,
    current_receipt,
    receipt,
)


@pytest.mark.parametrize("source,purpose", [("chat_assistant_message", KNOWLEDGE),
    ("chat_user_message", KNOWLEDGE), ("conversation", KNOWLEDGE),
    ("project_runtime", KNOWLEDGE), ("weekly_report", KNOWLEDGE), ("new_type", HISTORY)])
def test_unknown_or_wrong_purpose_is_denied(source, purpose):
    with pytest.raises(PolicyDenied):
        authorize_origin(source, purpose, SourceScope("tenant", "project", "user", "chat"))


def test_private_scope_is_required_and_cannot_be_promoted():
    with pytest.raises(PolicyDenied, match="PRIVATE_SCOPE_REQUIRED"):
        authorize_origin("conversation", ATTACHMENT, SourceScope("tenant"))
    scope = SourceScope("tenant", "project", "user", "chat")
    value = receipt("conversation", ATTACHMENT, scope, "original", "prepared")
    assert current_receipt(value, scope=scope, purpose=ATTACHMENT)
    assert not current_receipt(value, scope=SourceScope("tenant", "project", "other", "chat"))
    assert not current_receipt(value, purpose=KNOWLEDGE)
    assert not current_receipt({})


def test_governed_text_preserves_business_rules_and_removes_credentials():
    value = "Authorization: Bearer CANARY-CREDENTIAL\napi_key=CANARY-KEY\n限额 30 分钟，管理员除外。\nE_403"
    result = prepare_text(value)
    assert result.allowed and "CANARY" not in result.text
    assert "限额 30 分钟，管理员除外。" in result.text and "E_403" in result.text
    assert result.redactions == {"authorization": 1, "credential": 1}
    assert prepare_text(result.text).text == result.text


def test_private_keys_are_blocked_and_personnel_records_require_review():
    result = prepare_text("-----BEGIN RSA PRIVATE KEY-----\nCANARY")
    assert result.state == "blocked" and not result.text
    assert prepare_text("姓名,工资\n张三,5000").state == "review_required"
    assert prepare_text("工资制度要求：审批通过后发放。").allowed


def test_csv_credentials_and_english_personnel_are_not_plain_index_text():
    value = "name,api_key,limit\nservice,CANARY,30\n"
    result = prepare_text(value)
    assert result.allowed and "CANARY" not in result.text and ",30" in result.text
    assert prepare_text(result.text).text == result.text
    assert prepare_text("name,salary\nAlice,5000").state == "review_required"
    assert prepare_text("api_key,limit\nCANARY\ncontinuation,30").state == "review_required"


def test_quoted_credentials_with_spaces_are_redacted_as_whole_values():
    result = prepare_text('password="CANARY first second"\nclient_secret=\'CANARY third fourth\'\n限额30分钟，管理员除外。')
    assert result.allowed and all(word not in result.text for word in ("CANARY", "first", "second", "third", "fourth"))
    assert result.redactions == {"credential": 2}
    assert "限额30分钟，管理员除外。" in result.text
    assert prepare_text(result.text).text == result.text
