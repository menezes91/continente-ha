"""Transferir diagnósticos: a exportação dos merges e das encomendas.

É o ficheiro que o `compras-mcp importar-ha` lê. Passa pela autenticação do
Home Assistant, ao contrário das rotas do painel, e não leva credenciais nem
sessões: só o que está nos CSV e no histórico de encomendas.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return await hass.async_add_executor_job(_export, coordinator)


def _export(coordinator) -> dict[str, Any]:
    sync, orders = coordinator.sync, coordinator.orders
    return {
        "merges": [e for entries in list(sync.store.rows.values()) for e in entries],
        "itens": list(sync.items.rows.values()),
        "encomendas": [orders.order(o["numero"]) for o in orders.orders()],
    }
