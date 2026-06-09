"""Thin Amazon SES wrapper using send_raw_email so we control the Message-ID
header (reply threading in checkpoint 3 matches on it)."""

from email.message import EmailMessage
from email.utils import formataddr

import boto3

from dispatch.config import get_settings


def build_mime(
    *,
    from_address: str,
    from_display_name: str | None,
    to_address: str,
    subject: str,
    body: str,
    smtp_message_id: str,
    list_unsubscribe_url: str | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_display_name or "", from_address))
    msg["To"] = to_address
    msg["Subject"] = subject
    msg["Message-ID"] = smtp_message_id
    if list_unsubscribe_url:
        msg["List-Unsubscribe"] = f"<{list_unsubscribe_url}>"
    msg.set_content(body)
    return msg


def send_raw(
    *,
    from_address: str,
    from_display_name: str | None,
    to_address: str,
    subject: str,
    body: str,
    smtp_message_id: str,
    list_unsubscribe_url: str | None = None,
) -> str:
    """Send via SES and return the provider MessageId. SES errors propagate."""
    msg = build_mime(
        from_address=from_address,
        from_display_name=from_display_name,
        to_address=to_address,
        subject=subject,
        body=body,
        smtp_message_id=smtp_message_id,
        list_unsubscribe_url=list_unsubscribe_url,
    )
    client = boto3.client("ses", region_name=get_settings().ses_region)
    response = client.send_raw_email(
        Source=from_address,
        Destinations=[to_address],
        RawMessage={"Data": msg.as_bytes()},
    )
    return response["MessageId"]
