from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries


class CezPndOptionsFlowHandler(config_entries.OptionsFlow):
    """Options flow pro ČEZ PND."""

    async def async_step_init(self, user_input=None):
        """Jediný krok options flow."""
        preset_values = ["12", "24", "36", "48", "60", "72", "84", "96", "108", "120"]

        backfill_values = ["7", "30", "90", "180", "365", "730"]

        if user_input is not None:
            history_months = int(user_input["history_months"])
            history_months = max(1, min(history_months, 120))
            backfill_days = int(user_input.get("statistics_backfill_days", 30))
            backfill_days = max(1, min(backfill_days, 730))

            return self.async_create_entry(
                title="Nastavení historie",
                data={
                    "history_months": history_months,
                    "statistics_backfill_days": backfill_days,
                    "price_vt": max(float(user_input.get("price_vt") or 0), 0.0),
                    "price_nt": max(float(user_input.get("price_nt") or 0), 0.0),
                    "fixed_monthly_fee": max(
                        float(user_input.get("fixed_monthly_fee") or 0), 0.0
                    ),
                },
            )

        current = str(self.config_entry.options.get("history_months", 24) or 24)

        if current not in preset_values:
            current = "24"

        current_backfill = str(
            self.config_entry.options.get("statistics_backfill_days", 30) or 30
        )
        if current_backfill not in backfill_values:
            current_backfill = "30"

        schema = vol.Schema(
            {
                vol.Required("history_months", default=current): vol.In(
                    {
                        "12": "12 měsíců",
                        "24": "24 měsíců",
                        "36": "36 měsíců",
                        "48": "48 měsíců",
                        "60": "60 měsíců",
                        "72": "72 měsíců",
                        "84": "84 měsíců",
                        "96": "96 měsíců",
                        "108": "108 měsíců",
                        "120": "120 měsíců",
                    }
                ),
                # Only used the first time: how far back to import the hourly
                # consumption and the VT/NT statistics.
                vol.Required(
                    "statistics_backfill_days", default=current_backfill
                ): vol.In({value: f"{value} dní" for value in backfill_values}),
                # Optional prices (incl. VAT) for the cost statistic used by the
                # Energy dashboard. 0 = no cost statistic.
                vol.Optional(
                    "price_vt",
                    default=float(self.config_entry.options.get("price_vt", 0) or 0),
                ): vol.Coerce(float),
                vol.Optional(
                    "price_nt",
                    default=float(self.config_entry.options.get("price_nt", 0) or 0),
                ): vol.Coerce(float),
                vol.Optional(
                    "fixed_monthly_fee",
                    default=float(
                        self.config_entry.options.get("fixed_monthly_fee", 0) or 0
                    ),
                ): vol.Coerce(float),
            }
        )

        return self.async_show_form(step_id="init", data_schema=schema, errors={})