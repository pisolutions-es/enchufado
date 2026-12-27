"""Sensor platform for Enchufado (live PVPC prices, 2.0TD tariff, and billing analytics)."""
from __future__ import annotations

import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import CURRENCY_EURO, EntityCategory, PERCENTAGE, UnitOfEnergy
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .coordinator import EnchufadoCoordinator
from .tariff import (
    TARIFF_PERIODS,
    compute_live_pvpc_summary,
    compute_monthly_analytics,
)
from .util import MADRID_TZ

SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="pvpc_price",
        translation_key="pvpc_price",
        icon="mdi:currency-eur",
        native_unit_of_measurement="€/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="tariff_period",
        translation_key="tariff_period",
        icon="mdi:clock-time-four-outline",
        device_class=SensorDeviceClass.ENUM,
        options=list(TARIFF_PERIODS),
    ),
    SensorEntityDescription(
        key="pvpc_cheapest_hour",
        translation_key="pvpc_cheapest_hour",
        icon="mdi:lightning-bolt-circle",
        native_unit_of_measurement="€/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="current_bill",
        translation_key="current_bill",
        icon="mdi:receipt-text",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY_EURO,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="projected_bill",
        translation_key="projected_bill",
        icon="mdi:chart-line",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY_EURO,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="monthly_consumption",
        translation_key="monthly_consumption",
        icon="mdi:transmission-tower",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="p3_valley_share",
        translation_key="p3_valley_share",
        icon="mdi:leaf",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="last_data_date",
        translation_key="last_data_date",
        icon="mdi:calendar-clock",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Enchufado sensors for a config entry."""
    coordinator: EnchufadoCoordinator = entry.runtime_data
    async_add_entities(
        EnchufadoSensor(coordinator, entry, desc) for desc in SENSORS
    )


class EnchufadoSensor(SensorEntity):
    """Native sensor backed by EnchufadoCoordinator local snapshots & live PVPC."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: EnchufadoCoordinator,
        entry,
        description: SensorEntityDescription,
    ) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._unsub = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, DOMAIN)},
            name="Enchufado",
            manufacturer="xMigux",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub = self._coordinator.add_listener(self._handle_coordinator_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()

    def _pvpc_summary(self) -> dict[str, Any]:
        return compute_live_pvpc_summary(self._coordinator.live_prices)

    def _monthly_stats(self) -> dict[str, Any]:
        return compute_monthly_analytics(
            self._coordinator.latest_consumptions,
            self._coordinator.latest_prices,
            self._coordinator.latest_bills,
        )

    @property
    def native_value(self) -> Any:
        key = self.entity_description.key
        if key == "pvpc_price":
            return self._pvpc_summary()["current_price"]
        if key == "tariff_period":
            return self._pvpc_summary()["current_period"]
        if key == "pvpc_cheapest_hour":
            summary = self._pvpc_summary()
            return summary["next_cheapest_price"] if summary["next_cheapest_price"] is not None else summary["cheapest_price"]

        stats = self._monthly_stats()
        if key == "current_bill":
            return stats["current_bill"]
        if key == "projected_bill":
            return stats["projected_bill"]
        if key == "monthly_consumption":
            return stats["monthly_kwh"]
        if key == "p3_valley_share":
            return stats["p3_pct"]
        if key == "last_data_date":
            return stats["last_data_date"]
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        key = self.entity_description.key
        if key == "pvpc_price":
            s = self._pvpc_summary()
            return {
                "period": s["current_period"],
                "today_min": s["today_min"],
                "today_max": s["today_max"],
                "today_mean": s["today_mean"],
                "cheapest_hour": s["cheapest_hour"],
                "next_cheapest_hour": s["next_cheapest_hour"],
                "next_cheapest_price": s["next_cheapest_price"],
                "tomorrow_available": s["tomorrow_available"],
                "tomorrow_mean": s["tomorrow_mean"],
                "today_prices": s["today_prices"],
                "tomorrow_prices": s["tomorrow_prices"],
            }
        if key == "tariff_period":
            s = self._pvpc_summary()
            return {
                "is_cheapest_window": s["is_cheapest_window"],
                "next_period": s["next_period"],
                "next_change_hour": s["next_change_hour"],
            }
        if key == "pvpc_cheapest_hour":
            s = self._pvpc_summary()
            return {
                "cheapest_hour_today": s["cheapest_hour"],
                "cheapest_price_today": s["cheapest_price"],
                "next_cheapest_hour": s["next_cheapest_hour"],
                "next_cheapest_price": s["next_cheapest_price"],
                "best_2h_window": s["best_2h_window"],
                "best_3h_window": s["best_3h_window"],
            }

        stats = self._monthly_stats()
        if key == "current_bill":
            latest = stats["latest_bill"] or {}
            start = latest.get("start_date")
            end = latest.get("end_date")
            return {
                "period_start": start.isoformat() if isinstance(start, datetime.date) else None,
                "period_end": end.isoformat() if isinstance(end, datetime.date) else None,
                "days_billed": stats["days_elapsed"],
                "power_cost": latest.get("power_cost"),
                "energy_cost": latest.get("energy_cost"),
                "rent_cost": latest.get("rent_cost"),
                "tax_cost": latest.get("tax_cost"),
                "total_consumption": latest.get("total_consumption"),
                "previous_bill": stats["previous_bill"],
                "mom_delta_pct": stats["mom_delta_pct"],
            }
        if key == "projected_bill":
            return {
                "month": stats["month"],
                "days_elapsed": stats["days_elapsed"],
                "days_in_month": stats["days_in_month"],
                "daily_avg_cost": stats["daily_avg_cost"],
                "daily_avg_kwh": stats["daily_avg_kwh"],
            }
        if key == "monthly_consumption":
            return {
                "month": stats["month"],
                "p1_kwh": stats["p1_kwh"],
                "p2_kwh": stats["p2_kwh"],
                "p3_kwh": stats["p3_kwh"],
                "p1_pct": stats["p1_pct"],
                "p2_pct": stats["p2_pct"],
                "p3_pct": stats["p3_pct"],
                "avg_price_kwh": stats["avg_price_kwh"],
                "monthly_energy_cost": stats["monthly_energy_cost"],
                "previous_month_kwh": stats["previous_month_kwh"],
            }
        if key == "p3_valley_share":
            return {
                "month": stats["month"],
                "p1_pct": stats["p1_pct"],
                "p2_pct": stats["p2_pct"],
                "p3_pct": stats["p3_pct"],
                "p1_kwh": stats["p1_kwh"],
                "p2_kwh": stats["p2_kwh"],
                "p3_kwh": stats["p3_kwh"],
            }
        if key == "last_data_date":
            blocked = self._coordinator.datadis.quota_blocked_until()
            last_fetch = self._coordinator.datadis.last_fetch_at()
            return {
                "lag_days": stats["lag_days"],
                "datadis_status": self._coordinator.datadis.last_error or "ok",
                "quota_blocked_until": (
                    datetime.datetime.fromtimestamp(blocked, MADRID_TZ).isoformat()
                    if blocked > 0
                    else None
                ),
                "last_datadis_fetch_at": (
                    datetime.datetime.fromtimestamp(last_fetch, MADRID_TZ).isoformat()
                    if last_fetch > 0
                    else None
                ),
            }
        return None
