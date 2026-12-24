import asyncio
from pathlib import Path

import pytest

from muse2api.drivers.browser.chromium import ChromiumProcess, ProcessInfo, is_chrome_process


def test_headless_shell_counts_as_a_browser_process():
    cmd = "/usr/lib/chromium/chromium-headless-shell --user-data-dir=/app/data/p"
    assert is_chrome_process(ProcessInfo(1, cmd))


def test_headless_shell_refuses_headful_mode():
    proc = ChromiumProcess("/usr/lib/chromium/chromium-headless-shell", 1,
                           Path("unused"), headless=False)
    with pytest.raises(RuntimeError, match="cannot open a window"):
        asyncio.run(proc.start())
