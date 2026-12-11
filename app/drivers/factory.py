from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Type

from app.core.config import config_manager
from app.drivers.base import BaseCliDriver


class CliDriverFactory:
    """
    Factory & Registry for multi-model CLI drivers.
    Adding a new AI CLI only requires implementing BaseCliDriver and registering it with @register_driver("name").
    """

    _registry: Dict[str, Type[BaseCliDriver]] = {}
    _instances: Dict[str, BaseCliDriver] = {}

    @classmethod
    def register(cls, provider_name: str) -> Callable[[Type[BaseCliDriver]], Type[BaseCliDriver]]:
        key = provider_name.strip().lower()

        def decorator(driver_cls: Type[BaseCliDriver]) -> Type[BaseCliDriver]:
            driver_cls.provider_name = key
            cls._registry[key] = driver_cls
            return driver_cls

        return decorator

    @classmethod
    def get_driver(cls, provider_name: Optional[str] = None) -> BaseCliDriver:
        key = (provider_name or str(config_manager.get("drivers.default_provider", "agy"))).strip().lower()
        if key not in cls._registry:
            available = ", ".join(sorted(cls._registry.keys()))
            raise ValueError(f"Unsupported CLI provider '{key}'. Available providers: [{available}]")
        if key not in cls._instances:
            cls._instances[key] = cls._registry[key]()
        return cls._instances[key]

    @classmethod
    def list_providers(cls) -> List[str]:
        return sorted(cls._registry.keys())

    @classmethod
    async def list_all_models(cls, force_refresh: bool = False) -> Dict[str, List[Dict[str, Any]]]:
        result: Dict[str, List[Dict[str, Any]]] = {}
        for name in cls.list_providers():
            if name == "mock":
                continue
            driver = cls.get_driver(name)
            health = await driver.health_check()
            if not health.get("available", False):
                continue
            try:
                result[name] = await driver.list_models(force_refresh=force_refresh)
            except Exception as exc:
                result[name] = [{"error": str(exc)}]
        return result

    @classmethod
    async def get_all_quotas(cls, force_refresh: bool = False) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for name in cls.list_providers():
            if name == "mock":
                continue
            driver = cls.get_driver(name)
            health = await driver.health_check()
            if not health.get("available", False):
                continue
            try:
                result[name] = await driver.get_quota(force_refresh=force_refresh)
            except Exception as exc:
                result[name] = {"error": str(exc)}
        return result


def register_driver(provider_name: str) -> Callable[[Type[BaseCliDriver]], Type[BaseCliDriver]]:
    return CliDriverFactory.register(provider_name)


def load_builtin_drivers() -> None:
    """Import all built-in drivers so their @register_driver decorators execute."""
    from app.drivers import agy_driver, codex_driver, mock_driver  # noqa: F401
