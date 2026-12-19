import logging
from threading import Thread

from hvcwatch import config
from hvcwatch.email_monitor import connect_imap
from hvcwatch.logging_config import setup_logging
from hvcwatch.research import run_worker
from hvcwatch.version import get_version_info

logger = logging.getLogger(__name__)


def main() -> None:
    """
    🚀 Start the IMAP monitor.

    Loads settings first, so missing config fails at startup, before logging starts.
    """
    settings = config.get_settings()
    setup_logging()

    version_info = get_version_info()
    logger.info("Starting HVC Watch email monitor version=%s", version_info)
    if settings.research_enabled or settings.daily_context_enabled:
        Thread(target=run_worker, name="research", daemon=True).start()
    elif settings.research_webhook_url or settings.daily_hvc_context:
        logger.warning(
            "Research disabled: check OpenCode URL, password and dedicated Discord webhook"
        )
    connect_imap(
        settings.imap_host,
        settings.fastmail_user,
        settings.fastmail_pass,
        settings.imap_folder,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
