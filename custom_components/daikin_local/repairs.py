"""Repair flows for Daikin Local."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .external_statistics import (
    ISSUE_SWITCH_ENERGY_DASHBOARD,
    async_switch_energy_dashboard,
)


class SwitchEnergyDashboardFlow(ConfirmRepairFlow):
    """Confirm, then point the Energy dashboard at the Daikin hourly series."""

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Run the switch once the user confirmed."""
        if user_input is not None:
            await async_switch_energy_dashboard(self.hass)
        return await super().async_step_confirm(user_input)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for a Daikin Local repair issue."""
    if issue_id == ISSUE_SWITCH_ENERGY_DASHBOARD:
        return SwitchEnergyDashboardFlow()
    msg = f"Unknown repair issue {issue_id}"
    raise ValueError(msg)
