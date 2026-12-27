"""Diagnostics support for the Enchufado integration.

Downloadable from Settings → Devices & Services → Enchufado → Download
diagnostics. Everything that identifies the user or the supply point is
redacted so the file can be shared in a public issue.
"""
from __future__ import annotations

import datetime
import os
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    BILLING_PERIODS_FILENAME,
    CONF_AUTHORIZED_NIF,
    CONF_CUPS,
    CONF_DATADIS_PASSWORD,
    CONF_DATADIS_USER,
    CONF_ESIOS_TOKEN,
    CONF_ZIP_CODE,
    DOMAIN,
    ENERGY_FILENAME,
)
from .util import MADRID_TZ

TO_REDACT = {
    CONF_DATADIS_USER,
    CONF_DATADIS_PASSWORD,
    CONF_AUTHORIZED_NIF,
    CONF_ESIOS_TOKEN,
    CONF_CUPS,
    CONF_ZIP_CODE,
    "unique_id",  # the unique_id is the CUPS
}


def _file_stats(base_path: str) -> dict[str, Any]:
    """Blocking: size/mtime of the local data files. Call via executor."""
    stats: dict[str, Any] = {}
    for name in (ENERGY_FILENAME, BILLING_PERIODS_FILENAME):
        path = os.path.join(base_path, name)
        try:
            st = os.stat(path)
        except OSError:
            stats[name] = {"exists": False}
            continue
        stats[name] = {
            "exists": True,
            "size_bytes": st.st_size,
            "modified": datetime.datetime.fromtimestamp(st.st_mtime, MADRID_TZ).isoformat(),
        }
    return stats


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    files = await hass.async_add_executor_job(
        _file_stats, coordinator.user_files_path or hass.config.path(DOMAIN)
    )
    blocked_until = coordinator.datadis.quota_blocked_until()
    last_fetch = coordinator.datadis.last_fetch_at()
    cooldown_s = int(coordinator.datadis.cooldown_remaining())

    return {
        "entry": {
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
            "unique_id": "**REDACTED**" if entry.unique_id else None,
        },
        "health": {
            # None = healthy; "auth"/"network"/"quota"/"no_token" otherwise.
            "datadis_last_error": coordinator.datadis.last_error,
            "ree_last_error": coordinator.ree.last_error,
            "quota_blocked_until": (
                datetime.datetime.fromtimestamp(
                    blocked_until, MADRID_TZ
                ).isoformat()
                if blocked_until > 0
                else None
            ),
            "datadis_last_fetch_at": (
                datetime.datetime.fromtimestamp(
                    last_fetch, MADRID_TZ
                ).isoformat()
                if last_fetch > 0
                else None
            ),
            "datadis_cooldown_remaining_s": cooldown_s,
        },
        "files": files,
    }
