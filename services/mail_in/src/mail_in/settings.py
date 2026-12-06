"""Deployment settings of the mail adapter. Product limits (domain, message size, rate) are panel settings that
control-api applies; nothing here decides whether a message is accepted."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr

from dcs_common.settings import DcsSettings

MIB = 1024 * 1024


class MailInSettings(DcsSettings):
    service_name: str = "mail-in"

    # smtp: the dev and CI receiver. ses: production, Amazon SES writes each message to S3 and notifies SQS.
    mail_in_mode: Literal["smtp", "ses"] = "smtp"

    # --- smtp mode
    mail_in_host: str = "127.0.0.1"
    mail_in_port: int = Field(default=2525, ge=1, le=65535)
    mail_in_hostname: str = "mail-in.dcs.local"
    # What the receiver reads at most: Amazon SES's own maximum. The product limit is the panel setting
    # wheels.email_in_max_message_mb (at most 40), checked by control-api.
    mail_in_max_message_mb: int = Field(default=40, ge=1, le=40)

    # --- ses mode
    mail_in_sqs_queue_url: str = ""
    mail_in_sqs_wait_s: int = Field(default=20, ge=0, le=20)
    # Long enough to copy a 40 MB message and call control-api twice; a failed attempt is retried after it.
    mail_in_sqs_visibility_s: int = Field(default=300, ge=30, le=43200)

    # --- control-api (its /internal/mail routes, with their own key)
    control_api_url: str = "http://localhost:8000"
    mail_hook_secret: SecretStr = SecretStr("")
    control_timeout_s: float = Field(default=30.0, gt=0)

    # --- object store: the platform bucket's staging prefix (and, in ses mode, the bucket SES writes to)
    s3_endpoint: str | None = "http://localhost:9000"
    s3_bucket: str = "dcs-data-local"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    aws_region: str = "ap-south-1"

    @property
    def max_message_bytes(self) -> int:
        return self.mail_in_max_message_mb * MIB


@lru_cache(maxsize=1)
def get_settings() -> MailInSettings:
    return MailInSettings()
