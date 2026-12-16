import logging

from sonspotplay.logs import RECENT, duration, setup_logging


def test_duration_reads_naturally():
    assert duration(4.24) == "4.2s"
    assert duration(75) == "1m15s"
    assert duration(3725) == "1h02m"
    assert duration(3 * 86400 + 7200) == "3d02h"


def test_file_keeps_info_and_up_and_recent_buffer_fills(tmp_path):
    root = logging.getLogger()
    before = list(root.handlers)
    log_file = tmp_path / "logs" / "bridge.log"
    try:
        setup_logging("DEBUG", str(log_file))
        log = logging.getLogger("sonspotplay.test")
        log.debug("chatty detail")
        log.info("Speaker Kitchen restarted")
        for handler in root.handlers:
            handler.flush()
        written = log_file.read_text()
        assert "Speaker Kitchen restarted" in written
        assert "chatty detail" not in written  # debug stays in the journal only
        assert any("Speaker Kitchen restarted" in line for line in RECENT.lines)
    finally:
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
                handler.close()


def test_unwritable_log_file_falls_back_to_journal(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("")
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        with caplog.at_level(logging.WARNING):
            setup_logging("INFO", str(blocker / "bridge.log"))
        assert "journal only" in caplog.text
    finally:
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
