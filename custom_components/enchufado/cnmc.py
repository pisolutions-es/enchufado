"""CNMC bill simulator.

Derived from pvpc_energy by yinyang17 (https://github.com/yinyang17/pvpc_energy).
Posts consumption data to the CNMC electricity comparator and retrieves bill estimates.
"""
import base64
import datetime
import logging
import re

import aiohttp

from .util import MADRID_TZ, madrid_timestamp, mask_cups as _mask_cups

_LOGGER = logging.getLogger(__name__)

_UPLOAD_URL = "https://comparador.cnmc.gob.es/api/publico/facturaluz/cargar/curvaConsumo"
_BILL_URL = (
    "https://comparador.cnmc.gob.es/api/publico/ofertas/pvpc"
    "?tipoContador=I"
    "&periodoFacturacion={start_date}%2C{end_date}"
    "&codigoPostal={zip_code}"
    "&bonoSocial=false&tipoConsumidor=1&categoria=1&contador=1"
    "&potenciaPrimeraFranja={power_high}"
    "&potenciaSegundaFranja={power_low}"
    "&consumo1=0&consumo2=0&consumo3=0"
    "&curvaConsumo={energy_file}"
    "&vivienda=false&tarifa=4&calculoAntiguo=false&autoconsumo=false"
    "&perfilConsumo=0"
    "&fechaInicio={start_date}&fechaFin={end_date}"
    "&potenciaAutoconsumo=3.5"
    "&inicioPFacturacion={start_timestamp}&finPFacturacion={end_timestamp}"
)

_MSG_OLD_FILE = "Aviso: El fichero de consumo introducido es demasiado antiguo"
_MSG_NO_DATA = "Aviso: No hay datos para el período de facturación"
_MSG_BAD_FILE = "Aviso: El formato del fichero de consumo no es el correcto"

_HEADERS = {"Content-Type": "application/json"}
_TIMEOUT = aiohttp.ClientTimeout(total=120, connect=15)

_session: aiohttp.ClientSession | None = None


async def _get_session() -> aiohttp.ClientSession:
    """Shared ClientSession (connection pool reused across billing periods)."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session


async def close_session() -> None:
    """Close the shared session; called on integration unload."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


async def calculate_bill(billing_period: dict, cups: str, consumptions: dict, zip_code: str):
    """Simulate a bill via CNMC.

    consumptions: {unix_timestamp: kwh_value}  (plain floats, not dicts)
    Returns (billing_period, csv_string | None).
    billing_period is mutated in place with cost fields on success.
    """
    _LOGGER.debug(
        "CNMC.calculate_bill: cups=%s periods=%s→%s power=%.1f/%.1f kW len=%d",
        _mask_cups(cups),
        billing_period["start_date"],
        billing_period["end_date"],
        billing_period["power_high"],
        billing_period["power_low"],
        len(consumptions),
    )

    timestamps = sorted(consumptions.keys())
    if len(consumptions) <= 24:
        return billing_period, None

    # Billing period must match consumption range exactly
    first_day = datetime.datetime.fromtimestamp(timestamps[0], MADRID_TZ).date()
    last_day = datetime.datetime.fromtimestamp(timestamps[-1], MADRID_TZ).date()
    if billing_period["start_date"] != first_day or billing_period["end_date"] != last_day:
        return billing_period, None

    # Check for gaps > 2 hours
    for i in range(1, len(timestamps)):
        if timestamps[i] - timestamps[i - 1] > 7200:
            _LOGGER.info("CNMC: non-consecutive timestamps at %s", timestamps[i - 1])
            return billing_period, None

    # Build CSV
    total_consumption = 0.0
    csv_lines = ["CUPS;Fecha;Hora;Consumo;Metodo_obtencion\r\n"]
    for ts in timestamps:
        dt = datetime.datetime.fromtimestamp(ts, MADRID_TZ)
        kwh = consumptions[ts]
        total_consumption += kwh
        csv_lines.append(
            f"{cups};{dt.strftime('%d/%m/%Y')};{dt.hour + 1};"
            f"{('%.3f' % kwh).replace('.', ',')};R\r\n"
        )
    csv_data = "".join(csv_lines)
    billing_period["total_consumption"] = total_consumption

    encoded = base64.b64encode(csv_data.encode("utf-8")).decode("utf-8")

    try:
        session = await _get_session()
        # Step 1: upload consumption curve
        energy_file = None
        async with session.post(
            _UPLOAD_URL,
            headers=_HEADERS,
            json={"file": f"data:text/csv;base64,{encoded}"},
            timeout=_TIMEOUT,
        ) as resp:
            response_text = await resp.text()

        if response_text.startswith(_MSG_OLD_FILE):
            _LOGGER.info("CNMC: period %s is too old for the API", billing_period["start_date"])
            billing_period["total_cost"] = "-"
            return billing_period, csv_data
        elif response_text.startswith(_MSG_NO_DATA):
            _LOGGER.info("CNMC: no data for period %s", billing_period["start_date"])
            return billing_period, csv_data
        elif response_text.startswith(_MSG_BAD_FILE) or response_text.startswith("Aviso:"):
            _LOGGER.warning("CNMC: API warning for %s: %s", billing_period["start_date"], response_text[:100])
            return billing_period, csv_data

        match = re.search(r"^(\D+\d+)-.*$", response_text)
        if match:
            energy_file = match.group(1)

        if not energy_file:
            _LOGGER.warning("CNMC: could not parse energy file ID from: %s", response_text[:100])
            return billing_period, csv_data

        # Step 2: request bill calculation
        url = _BILL_URL.format(
            zip_code=zip_code,
            power_high=billing_period["power_high"],
            power_low=billing_period["power_low"],
            energy_file=energy_file,
            start_date=(billing_period["start_date"] - datetime.timedelta(days=1)).isoformat(),
            end_date=billing_period["end_date"].isoformat(),
            start_timestamp=madrid_timestamp(billing_period["start_date"] - datetime.timedelta(days=1)) * 1000,
            end_timestamp=madrid_timestamp(billing_period["end_date"]) * 1000,
        )
        async with session.get(url, timeout=_TIMEOUT) as resp:
            if resp.status != 200:
                _LOGGER.warning("CNMC: bill request failed with status %s for %s",
                                resp.status, billing_period["start_date"])
                return billing_period, csv_data
            try:
                bill = await resp.json()
            except ValueError:
                _LOGGER.warning("CNMC: bill response is not JSON for %s", billing_period["start_date"])
                return billing_period, csv_data

        _LOGGER.debug("CNMC full response keys: %s", list(bill.keys()) if isinstance(bill, dict) else type(bill))
        gasto = bill.get("graficoGastoTotalActual") if isinstance(bill, dict) else None
        if gasto:
            try:
                # Do NOT overwrite start_date/end_date from
                # graficaConsumoDiario: those dates are the primary key of the
                # monthly period in billing_periods.csv and are matched against
                # generate_monthly_periods(). CNMC reports the previous day as
                # the first consumption day (the query itself asks for
                # start_date - 1 day), so mutating them made get_billing_periods
                # miss the canonical key and re-price the same month forever.
                total = float(gasto["importeTotal"])
                billing_period["total_cost"] = total
                billing_period["power_cost"] = float(gasto["importePotencia"])
                billing_period["energy_cost"] = float(gasto["importeEnergia"])
                billing_period["rent_cost"] = float(gasto["importeAlquiler"])
                billing_period["tax_cost"] = float(gasto["importeIVA"])
            except (KeyError, TypeError, ValueError, IndexError) as err:
                _LOGGER.warning("CNMC: incomplete bill payload for %s: %s",
                                billing_period["start_date"], err)
                return billing_period, csv_data
            _LOGGER.info("CNMC: bill for %s → %.2f €", billing_period["start_date"], total)
        else:
            _LOGGER.warning("CNMC: unexpected bill response for %s: %s", billing_period["start_date"], str(bill)[:200])
    except Exception as err:
        _LOGGER.error("CNMC: request failed for %s: %s", billing_period["start_date"], err)

    return billing_period, csv_data
