from __future__ import annotations

import re
from pathlib import Path

import pytest

from muse2api.accounts.model import Account
from muse2api.accounts.proxies import ProxyEntry
from muse2api.config import Settings
from muse2api.drivers.browser.environments import (
    LaunchSpec,
    build_launch_spec,
    chrome_proxy_arg,
    ensure_seed,
    fingerprint_args,
    proxy_config,
    seed_to_int,
    user_agent_for,
)

SEED = "a" * 24


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    options: dict[str, object] = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "fingerprint_os": "linux",
    }
    options.update(overrides)
    return Settings(**options)  # type: ignore[arg-type]


def test_launch_spec_is_stable_and_profile_is_derived(tmp_path: Path) -> None:
    account = Account(id="acc_stable", fingerprint_seed=SEED)
    settings = make_settings(tmp_path)

    first = build_launch_spec(account, settings)
    second = build_launch_spec(account, settings)

    assert isinstance(first, LaunchSpec)
    assert first == second
    assert first.account_id == "acc_stable"
    assert first.profile_name == "muse2api-acc_stable"
    assert first.user_data_dir == str(Path(settings.profile_dir) / "accounts" / "acc_stable")
    assert Path(first.user_data_dir).is_absolute()
    assert first.fingerprint_seed == seed_to_int(SEED)


def test_login_flag_only_changes_start_urls(tmp_path: Path) -> None:
    account = Account(id="acc_login", fingerprint_seed=SEED)
    settings = make_settings(tmp_path)

    with_login = build_launch_spec(account, settings)
    without_login = build_launch_spec(account, settings, login=False)

    assert with_login.start_urls == ["https://muse.ai/login"]
    assert without_login.start_urls == []
    assert with_login.launch_args == without_login.launch_args
    assert with_login.fingerprint_args == without_login.fingerprint_args


def test_two_accounts_are_isolated(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    left = build_launch_spec(Account(id="acc_left", fingerprint_seed="0" * 24), settings)
    right = build_launch_spec(Account(id="acc_right", fingerprint_seed="f" * 24), settings)

    assert left.user_data_dir != right.user_data_dir
    assert left.fingerprint_seed != right.fingerprint_seed
    differing = sum(
        getattr(left, name) != getattr(right, name)
        for name in ("user_data_dir", "fingerprint_seed", "user_agent", "timezone")
    )
    assert differing >= 3


def test_ensure_seed_is_idempotent_and_writes_back() -> None:
    account = Account(id="acc_seed")

    first = ensure_seed(account)
    second = ensure_seed(account)

    assert first == second == account.fingerprint_seed
    assert re.fullmatch(r"[0-9a-f]{24}", first)


def test_build_freezes_a_generated_seed(tmp_path: Path) -> None:
    account = Account(id="acc_fresh")
    settings = make_settings(tmp_path)

    first = build_launch_spec(account, settings)
    second = build_launch_spec(account, settings)

    assert account.fingerprint_seed is not None
    assert re.fullmatch(r"[0-9a-f]{24}", account.fingerprint_seed)
    assert first == second


def test_proxy_is_rendered_everywhere(tmp_path: Path) -> None:
    proxy = ProxyEntry(protocol="socks5", host="1.2.3.4", port=1080, username="u", password="p")
    account = Account(id="acc_proxy", fingerprint_seed=SEED)
    spec = build_launch_spec(account, make_settings(tmp_path), proxy=proxy)

    expected = {
        "type": "socks5",
        "host": "1.2.3.4",
        "port": 1080,
        "username": "u",
        "password": "p",
    }
    assert proxy_config(proxy) == expected
    assert chrome_proxy_arg(proxy) == "--proxy-server=socks5://u:p@1.2.3.4:1080"
    assert proxy_config(None) is None
    assert chrome_proxy_arg(None) is None

    assert spec.proxy_url == "socks5://u:p@1.2.3.4:1080"
    assert spec.proxy_mode == "custom"
    assert spec.proxy_config == expected
    assert "--disable-non-proxied-udp" in spec.fingerprint_args
    assert "--disable-non-proxied-udp" in spec.launch_args


def test_no_proxy_stays_direct(tmp_path: Path) -> None:
    account = Account(id="acc_direct", fingerprint_seed=SEED)
    spec = build_launch_spec(account, make_settings(tmp_path))

    assert spec.proxy_mode == "none"
    assert spec.proxy_url is None
    assert spec.proxy_config is None
    assert "--disable-non-proxied-udp" not in spec.fingerprint_args
    assert "--disable-non-proxied-udp" not in spec.launch_args
    for required in (
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-features=Translate",
    ):
        assert required in spec.launch_args


@pytest.mark.parametrize(
    ("os_name", "token"),
    [
        ("linux", "X11; Linux x86_64"),
        ("windows", "Windows NT 10.0; Win64; x64"),
        ("macos", "Macintosh; Intel Mac OS X 10_15_7"),
    ],
)
def test_user_agent_matches_platform(tmp_path: Path, os_name: str, token: str) -> None:
    settings = make_settings(tmp_path, fingerprint_os=os_name)
    seed = seed_to_int(SEED)

    ua = user_agent_for(seed, os_name)
    spec = build_launch_spec(Account(id="acc_ua", fingerprint_seed=SEED), settings)

    assert ua.startswith(f"Mozilla/5.0 ({token})")
    assert "Chrome/" in ua
    assert spec.user_agent == ua
    assert f"--fingerprint-platform={os_name}" in spec.fingerprint_args
    assert f"--fingerprint={seed}" in spec.fingerprint_args


def test_seed_to_int_is_stable_and_positive_32_bit() -> None:
    value = seed_to_int(SEED)

    assert value == seed_to_int(SEED)
    assert 0 < value < 2**32
    assert seed_to_int("0" * 24) != seed_to_int("1" * 24)


def test_language_and_timezone_args_are_self_consistent(tmp_path: Path) -> None:
    spec = build_launch_spec(Account(id="acc_lang", fingerprint_seed=SEED), make_settings(tmp_path))

    assert f"--lang={spec.locale}" in spec.launch_args
    assert f"--timezone={spec.timezone}" in spec.launch_args
    language = spec.locale.split("-")[0]
    assert language in {"en", "de", "fr", "es", "it", "nl", "pt", "ja", "ko", "sv", "pl", "zh"}
    assert fingerprint_args(spec.fingerprint_seed, make_settings(tmp_path)) == spec.fingerprint_args


def test_extra_launch_args_are_appended_once(tmp_path: Path):
    base = make_settings(tmp_path)
    custom = make_settings(
        tmp_path, browser_launch_args="--no-sandbox --disable-dev-shm-usage --no-sandbox")
    account = Account(label="acc-args", cookies={})
    spec = build_launch_spec(account, custom, login=False)
    assert "--no-sandbox" in spec.launch_args
    assert "--disable-dev-shm-usage" in spec.launch_args
    assert spec.launch_args.count("--no-sandbox") == 1
    # The default settings add nothing.
    assert "--no-sandbox" not in build_launch_spec(account, base, login=False).launch_args
