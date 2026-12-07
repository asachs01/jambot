"""Tests for the application entry point."""
import logging
from unittest.mock import MagicMock, patch

from src import main as main_module


def test_main_does_not_log_any_part_of_the_bot_token(caplog):
    """The Discord bot token (even a prefix) must never be written to logs."""
    token = "MTIzNDU2Nzg5MDEyMzQ1Njc4.Gabcde.supersecretsecretsecretsecretsecret"
    fake_bot = MagicMock()

    with patch.object(main_module.Config, "DISCORD_BOT_TOKEN", token), \
            patch.object(main_module.Config, "validate"), \
            patch.object(main_module, "JamBot", return_value=fake_bot), \
            caplog.at_level(logging.DEBUG, logger="jambot"):
        # The project logger doesn't propagate by default in every setup.
        logging.getLogger("jambot").addHandler(caplog.handler)
        try:
            main_module.main()
        finally:
            logging.getLogger("jambot").removeHandler(caplog.handler)

    fake_bot.run.assert_called_once()
    assert token[:8] not in caplog.text
    assert token not in caplog.text
