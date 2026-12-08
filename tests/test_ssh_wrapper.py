import logging

import pytest

from ssh_open.ssh_wrapper import build_ssh_command, get_asset, setup_logging


@pytest.fixture
def clean_root_logger():
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield root
    for handler in root.handlers:
        if handler not in saved_handlers:
            handler.close()
    root.handlers, root.level = saved_handlers, saved_level


@pytest.mark.parametrize(
    ("verbose", "term_level"), [(False, logging.WARNING), (True, logging.INFO)]
)
def test_setup_logging(clean_root_logger, tmp_path, verbose, term_level):
    saved = clean_root_logger.handlers[:]
    log_file = tmp_path / "sub" / "ssh-open.log"
    setup_logging(verbose=verbose, log_file=log_file)

    added = [h for h in clean_root_logger.handlers if h not in saved]
    file_handler, term_handler = added
    assert isinstance(file_handler, logging.FileHandler)
    assert term_handler.level == term_level

    logging.getLogger("ssh_open.test").info("hello")
    file_handler.flush()
    assert "hello" in log_file.read_text()


@pytest.mark.parametrize("name", ["browser", "env", "find-sock"])
def test_asset_is_readable_with_lf_endings(name):
    with get_asset(name).open("rb") as f:
        content = f.read()

    assert content
    # Assets are executed by the remote shell; CRLF would break them.
    assert b"\r\n" not in content


def test_build_ssh_command():
    sock = "/home/u/.ssh-open/sock/abc.sock"
    cmd = build_ssh_command("host", ["-p", "2222"], host_port=5555, remote_sock=sock)

    assert cmd[0] == "ssh"
    assert cmd[cmd.index("-R") + 1] == f"{sock}:localhost:5555"
    assert cmd.index("-p") < cmd.index("host")
    assert cmd[-1].startswith(f"export SSH_OPEN_SOCK={sock};")
