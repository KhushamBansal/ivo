from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.mcp_gateway.email_send_bind import bind_email_send_args, is_placeholder_recipient, last_gmail_draft_from_messages


def test_placeholder_example_dot_com_is_detected():
    assert is_placeholder_recipient("recipient@example.com")
    assert is_placeholder_recipient(["recipient@example.com"])
    assert not is_placeholder_recipient("recipient@sample.invalid")


def test_yes_after_draft_binds_real_gmail_recipient_not_example_com():
    messages = [
        HumanMessage(content="send a mail to the recipient wishing him happy birthday."),
        AIMessage(
            content="",
            tool_calls=[{
                "name": "email_draft",
                "args": {
                    "to": "recipient@sample.invalid",
                    "subject": "Happy Birthday!",
                    "body": "Dear the recipient,\n\nHappy birthday!\n",
                },
                "id": "call_draft",
            }],
        ),
        ToolMessage(
            content="Created Gmail draft r-test-draft to recipient@sample.invalid. Message id test-message-id.",
            tool_call_id="call_draft",
            name="email_draft",
        ),
        AIMessage(content="I've created a draft wishing the recipient a happy birthday. Would you like me to send it?"),
        HumanMessage(content="yes"),
    ]
    bound = bind_email_send_args(
        {
            "to": "recipient@example.com",
            "subject": "Happy Birthday!",
            "body": "Dear the recipient,\n\nWishing you a very Happy Birthday!\n\nBest wishes,\n[Your Name]",
        },
        messages=messages,
        last_user_text="yes",
    )
    assert bound["to"] == "recipient@sample.invalid"
    assert bound["draft_id"] == "r-test-draft"
    assert "[Your Name]" not in bound["body"]
    assert "Happy birthday" in bound["body"]


def test_explicit_new_recipient_is_kept_when_not_a_confirmation():
    messages = [
        AIMessage(
            content="",
            tool_calls=[{
                "name": "email_draft",
                "args": {"to": "recipient@sample.invalid", "subject": "Hi", "body": "Hello"},
                "id": "call_draft",
            }],
        ),
        ToolMessage(
            content="Created Gmail draft abc to recipient@sample.invalid.",
            tool_call_id="call_draft",
            name="email_draft",
        ),
        HumanMessage(content="send it to other@sample.invalid instead"),
    ]
    bound = bind_email_send_args(
        {"to": "other@sample.invalid", "subject": "Hi", "body": "Hello"},
        messages=messages,
        last_user_text="send it to other@sample.invalid instead",
    )
    assert bound["to"] == "other@sample.invalid"
    assert "draft_id" not in bound


def test_last_draft_parser_reads_tool_result():
    messages = [
        ToolMessage(
            content="Created Gmail draft r-1 to recipient@sample.invalid. Message id 99.",
            tool_call_id="call_draft",
            name="email_draft",
        )
    ]
    draft = last_gmail_draft_from_messages(messages)
    assert draft["to"] == "recipient@sample.invalid"
    assert draft["draft_id"] == "r-1"
