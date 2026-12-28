"""Power conventions used by the displays."""


def house_consumption_kw(solar_kw, battery_kw, grid_kw):
    """Grid import and battery charging are positive in Sigen telemetry."""
    return solar_kw - battery_kw + grid_kw


def grid_power_for_display(grid_import_power):
    """Display export as positive and import as negative, in the input units."""
    return -grid_import_power if grid_import_power else 0.0
