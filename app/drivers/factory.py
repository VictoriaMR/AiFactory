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
    def resolve_provider(cls, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> str:
        """
        Determine target CLI provider:
        1. Explicit provider/cli parameter in request.
        2. Optional prefix match in config drivers.model_routing (e.g. {"gpt-": "codex", "gemini-": "agy"}).
        3. Fallback to drivers.default_provider.
        """
        if provider_name and str(provider_name).strip():
            return str(provider_name).strip().lower()

        if model_name and str(model_name).strip():
            model_lower = str(model_name).strip().lower()
            routing = config_manager.get("drivers.model_routing", {})
            if isinstance(routing, dict):
                for prefix, target_provider in routing.items():
                    if prefix and model_lower.startswith(str(prefix).lower()):
                        return str(target_provider).strip().lower()

        return str(config_manager.get("drivers.default_provider", "agy")).strip().lower()

    @classmethod
    def get_driver(cls, provider_name: Optional[str] = None) -> BaseCliDriver:
        key = cls.resolve_provider(provider_name=provider_name)
        if key not in cls._registry:
            available = ", ".join(sorted(cls._registry.keys()))
            raise ValueError(f"Unsupported CLI provider '{key}'. Available providers: [{available}]")
        if key not in cls._instances:
            cls._instances[key] = cls._registry[key]()
        driver = cls._instances[key]
        if not driver.is_enabled():
            raise ValueError(f"CLI provider '{key}' is disabled in config.json")
        return driver

    @classmethod
    def list_providers(cls) -> List[str]:
        return sorted(cls._registry.keys())

    @classmethod
    async def list_all_models_unified(cls, force_refresh: bool = False) -> Dict[str, Any]:
        """Return all available CLI providers' models & quotas in one unified structure."""
        import time

        all_models: List[Dict[str, Any]] = []
        active_providers: List[str] = []
        errors: Dict[str, str] = {}

        for name in cls.list_providers():
            if name == "mock":
                continue
            driver = cls.get_driver(name)
            if not driver.is_enabled():
                continue
            health = await driver.health_check()
            if not health.get("available", False):
                continue
            active_providers.append(name)
            try:
                items = await driver.list_models_with_quota(force_refresh=force_refresh)
                all_models.extend(items)
            except Exception as exc:
                errors[name] = str(exc)

        return {
            "fetched_at": int(time.time()),
            "providers": active_providers,
            "total": len(all_models),
            "models": all_models,
            "errors": errors,
        }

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
