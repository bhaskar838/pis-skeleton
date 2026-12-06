"""``python -m mail_in``: the SMTP receiver (dev, CI) or the SES poller (production), per ``DCS_MAIL_IN_MODE``."""

from __future__ import annotations

import asyncio
import logging

from dcs_common.logging import configure_logging
from mail_in.control import ControlClient
from mail_in.settings import MailInSettings, get_settings
from mail_in.store import Staging, s3_client

log = logging.getLogger(__name__)


async def serve(settings: MailInSettings) -> None:
    # Settings are checked before any client exists (boto3 would start looking for credentials).
    secret = settings.mail_hook_secret.get_secret_value()
    if not secret:
        raise SystemExit("DCS_MAIL_HOOK_SECRET is required")
    if settings.mail_in_mode == "ses" and not settings.mail_in_sqs_queue_url:
        raise SystemExit("DCS_MAIL_IN_SQS_QUEUE_URL is required in ses mode")
    control = ControlClient(settings.control_api_url, secret, timeout=settings.control_timeout_s)
    staging = Staging(s3_client(settings), settings.s3_bucket)
    try:
        if settings.mail_in_mode == "ses":
            from mail_in.ses import SesPoller, sqs_client

            poller = SesPoller(
                sqs_client(settings.aws_region),
                settings.mail_in_sqs_queue_url,
                staging,
                control,
                wait_s=settings.mail_in_sqs_wait_s,
                visibility_s=settings.mail_in_sqs_visibility_s,
            )
            log.info("mail-in polling SES notifications")
            await poller.run()
        else:
            from mail_in.smtp import Handler, smtp_factory

            factory = smtp_factory(
                Handler(control, staging),
                hostname=settings.mail_in_hostname,
                max_bytes=settings.max_message_bytes,
            )
            server = await asyncio.get_running_loop().create_server(
                factory, settings.mail_in_host, settings.mail_in_port
            )
            log.info("mail-in listening for SMTP", extra={"port": settings.mail_in_port})
            async with server:
                await server.serve_forever()
    finally:
        await control.aclose()


def run() -> None:
    settings = get_settings()
    configure_logging(settings.service_name, settings.log_level)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    run()
