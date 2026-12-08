"""Service container wired once at startup and stored on ``app.state.services``."""

from __future__ import annotations

from dataclasses import dataclass

from ..accounts.credentials import JsonCredentialStore
from ..accounts.pool import AccountPool
from ..accounts.proxies import JsonProxyStore, ProxyPool
from ..accounts.store import JsonAccountStore
from ..auth.keys import KeyStore
from ..config import Settings
from ..core.matting import Matting
from ..core.media import MediaStore
from ..drivers.base import MuseDriver
from ..drivers.registry import create_driver
from .gateway import Gateway
from .login import LoginService
from .request_log import RequestLog, current_record
from .tasks import Task, TaskManager


@dataclass
class Services:
    settings: Settings
    driver: MuseDriver
    pool: AccountPool
    gateway: Gateway
    tasks: TaskManager
    media: MediaStore
    matting: Matting
    keys: KeyStore
    requests: RequestLog
    proxies: ProxyPool
    credentials: JsonCredentialStore
    logins: LoginService

    @classmethod
    def build(cls, settings: Settings, driver: MuseDriver | None = None) -> Services:
        settings.ensure_dirs()
        driver = driver or create_driver(settings)
        proxies = ProxyPool(
            JsonProxyStore(settings.proxies_file),
            health_url=settings.proxy_health_url,
            ip_echo_url=settings.ip_echo_url,
            connect_timeout=settings.proxy_connect_timeout,
            timeout=settings.proxy_timeout,
            strategy=settings.proxy_strategy,
            health_interval=settings.proxy_health_interval,
            strict=settings.proxy_require_binding,
        )
        attach = getattr(driver, "attach_proxy_pool", None)
        if callable(attach):
            attach(proxies)
        pool = AccountPool(
            JsonAccountStore(settings.accounts_file),
            strategy=settings.pool_strategy,
            max_concurrency=settings.account_max_concurrency,
            cooldown=settings.account_cooldown,
            acquire_timeout=settings.pool_acquire_timeout,
            can_serve=proxies.serves if settings.proxy_require_binding else None,
        )
        requests = RequestLog(settings.requests_db)
        credentials = JsonCredentialStore(settings.credentials_file)
        ant_backend = getattr(driver, "ant_backend", None)
        logins = LoginService(
            settings, pool, proxies, backend=ant_backend,
            release_account=driver.discard_session if ant_backend is not None else None,
        )

        async def record_outcome(task: Task) -> None:
            record = current_record.get()
            await requests.finish_task(task.id, task.status.value, task.updated_at,
                                       (task.error or {}).get("message"),
                                       record.get("account_id") if record else None)

        return cls(
            settings=settings,
            driver=driver,
            pool=pool,
            gateway=Gateway(pool, driver, max_failover=settings.max_failover),
            tasks=TaskManager(settings.tasks_file, on_finish=record_outcome),
            media=MediaStore(settings.media_dir),
            matting=Matting(settings.matting_model),
            keys=KeyStore(settings.keys_file),
            requests=requests,
            proxies=proxies,
            credentials=credentials,
            logins=logins,
        )
