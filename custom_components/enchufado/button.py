"""Button platform for Enchufado (manual import, live PVPC refresh, reprocess)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .coordinator import EnchufadoCoordinator

BUTTONS: tuple[ButtonEntityDescription, ...] = (
    ButtonEntityDescription(
        key="import_data",
        translation_key="import_data",
        icon="mdi:cloud-download-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    ButtonEntityDescription(
        key="refresh_pvpc",
        translation_key="refresh_pvpc",
        icon="mdi:currency-eur",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    ButtonEntityDescription(
        key="reprocess_data",
        translation_key="reprocess_data",
        icon="mdi:database-refresh-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Enchufado diagnostic buttons."""
    coordinator: EnchufadoCoordinator = entry.runtime_data
    async_add_entities(
        EnchufadoButton(coordinator, entry, desc) for desc in BUTTONS
    )


class EnchufadoButton(ButtonEntity):
    """Manual action button attached to the Enchufado device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EnchufadoCoordinator,
        entry,
        description: ButtonEntityDescription,
    ) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def available(self) -> bool:
        return True

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, DOMAIN)},
            name="Enchufado",
            manufacturer="xMigux",
        )

    async def async_press(self) -> None:
        key = self.entity_description.key
        if key == "refresh_pvpc":
            await self._coordinator.async_refresh_live_prices(force=True)
        elif key == "import_data":
            await self.hass.services.async_call(
                DOMAIN, "import_energy_data", blocking=False
            )
        elif key == "reprocess_data":
            await self.hass.services.async_call(
                DOMAIN, "reprocess_energy_data", blocking=False
            )
