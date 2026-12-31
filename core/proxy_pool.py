"""Proxy pool backed by the application database."""

from datetime import datetime, timezone
import threading
from typing import Optional

from sqlalchemy import case, update
from sqlmodel import Session, select

from .db import ProxyModel, engine
from .proxy_utils import build_requests_proxy_config, normalize_proxy_url


class ProxyPool:
    def __init__(self):
        self._index = 0
        self._lock = threading.Lock()

    def _report(self, url: str, **values) -> None:
        statement = update(ProxyModel).values(last_checked=datetime.now(timezone.utc), **values)
        with engine.begin() as connection:
            if connection.execute(statement.where(ProxyModel.url == url)).rowcount:
                return

        normalized = normalize_proxy_url(url)
        if not normalized:
            return
        with Session(engine) as session:
            urls = session.exec(select(ProxyModel.url)).all()
        match = normalized if normalized in urls else next(
            (stored for stored in urls if normalize_proxy_url(stored) == normalized), None
        )
        if match:
            with engine.begin() as connection:
                connection.execute(statement.where(ProxyModel.url == match))

    def get_next(self, region: str = "") -> Optional[str]:
        """Return the next active proxy, biased toward higher success rate."""
        with Session(engine) as s:
            q = select(ProxyModel).where(ProxyModel.is_active == True)
            if region:
                q = q.where(ProxyModel.region == region)
            proxies = s.exec(q).all()
            if not proxies:
                return None
            proxies.sort(
                key=lambda p: p.success_count / max(p.success_count + p.fail_count, 1),
                reverse=True,
            )
            with self._lock:
                idx = self._index % len(proxies)
                self._index += 1
            return proxies[idx].url

    def report_success(self, url: str) -> None:
        self._report(url, success_count=ProxyModel.success_count + 1, is_active=True)

    def report_fail(self, url: str) -> None:
        disable = (ProxyModel.success_count == 0) & (ProxyModel.fail_count + 1 >= 5)
        self._report(url, fail_count=ProxyModel.fail_count + 1,
                     is_active=case((disable, False), else_=ProxyModel.is_active))

    def check_all(self) -> dict:
        """Probe all configured proxies against a neutral endpoint."""
        import requests

        with Session(engine) as s:
            proxies = s.exec(select(ProxyModel)).all()
        results = {"ok": 0, "fail": 0}
        for p in proxies:
            try:
                r = requests.get(
                    "https://httpbin.org/ip",
                    proxies=build_requests_proxy_config(p.url),
                    timeout=8,
                )
                if r.status_code == 200:
                    self.report_success(p.url)
                    results["ok"] += 1
                    continue
            except Exception:
                pass
            self.report_fail(p.url)
            results["fail"] += 1
        return results


proxy_pool = ProxyPool()
