from __future__ import annotations

import copy
import json
import re

import httpx
import pytest

from agentcore.builtin_tools import calculate_trend
from agentcore.memory import InMemoryStore
from agentcore.sources import HttpJson, SourceKind, SourceStatus
from agentcore.sources.eurostat import INDICATORS, EurostatSource, JsonStat, _flag_codes, _normalize_geo
from agentcore.tools import ToolContext, ToolError

# Fixtures: real Eurostat API responses (statistics/1.0, observed 2026-12-02) for
# the exact queries the tool sends. Trimmed: extension annotations/description
# and identity time labels dropped; values, flags and structure kept as served.

RETAIL_ONLINE_PL = {  # sts_trtu_m, G4791, PL, lastTimePeriod=12
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {"0": 131.6, "1": 132.8, "2": 118.1, "3": 115.3, "4": 120.8, "5": 112.7, "6": 117.1, "7": 112.5, "8": 112.8, "9": 113.6},
    "status": {"8": "p", "9": "p"},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 1, 12],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G4791": 0}, "label": {"G4791": "Retail sale via mail order houses or via Internet"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"PL": 0}, "label": {"PL": "Poland"}}},
        "time": {"label": "Time", "category": {"index": {"2025-11": 0, "2025-12": 1, "2026-01": 2, "2026-02": 3, "2026-03": 4, "2026-04": 5, "2026-05": 6, "2026-06": 7, "2026-07": 8, "2026-08": 9, "2026-09": 10, "2026-10": 11}}},
    },
    "extension": {"status": {"label": {"p": "provisional"}}},
}

CONFIDENCE_EU27 = {  # ei_bsco_m, BS-CSMCI, SA, EU27_2020, lastTimePeriod=12
    "version": "2.0",
    "class": "dataset",
    "label": "Consumers confidence indicator and survey results - monthly data",
    "source": "ESTAT",
    "updated": "2026-11-27T11:00:00+0100",
    "value": {"0": -13.1, "1": -12.4, "2": -12.2, "3": -15.8, "4": -19.8, "5": -18.2, "6": -17.0, "7": -15.2, "8": -15.0, "9": -16.1, "10": -17.3, "11": -16.5},
    "id": ["freq", "indic", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 12],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic": {"label": "Indicator", "category": {"index": {"BS-CSMCI": 0}, "label": {"BS-CSMCI": "Consumer confidence indicator"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SA": 0}, "label": {"SA": "Seasonally adjusted data, not calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"BAL": 0}, "label": {"BAL": "Balance"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"EU27_2020": 0}, "label": {"EU27_2020": "European Union - 27 countries (from 2020)"}}},
        "time": {"label": "Time", "category": {"index": {"2025-12": 0, "2026-01": 1, "2026-02": 2, "2026-03": 3, "2026-04": 4, "2026-05": 5, "2026-06": 6, "2026-07": 7, "2026-08": 8, "2026-09": 9, "2026-10": 10, "2026-11": 11}}},
    },
}

HICP_CLOTHING_PL = {  # prc_hicp_minr, RCH_A, CP03, PL, lastTimePeriod=12
    "version": "2.0",
    "class": "dataset",
    "label": "Harmonised index of consumer prices (HICP) - ECOICOP ver.2 - indices and rates of change, monthly data",
    "source": "ESTAT",
    "updated": "2026-12-01T11:00:00+0100",
    "value": {"0": -3.0, "1": -3.0, "2": -3.8, "3": -3.2, "4": -3.0, "5": -3.5, "6": -3.2, "7": -3.7, "8": -2.9, "9": -3.5, "10": -3.8},
    "id": ["freq", "unit", "coicop18", "geo", "time"],
    "size": [1, 1, 1, 1, 12],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"RCH_A": 0}, "label": {"RCH_A": "Annual rate of change"}}},
        "coicop18": {"label": "Classification of individual consumption by purpose (COICOP) - 2018", "category": {"index": {"CP03": 0}, "label": {"CP03": "Clothing and footwear"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"PL": 0}, "label": {"PL": "Poland"}}},
        "time": {"label": "Time", "category": {"index": {"2025-12": 0, "2026-01": 1, "2026-02": 2, "2026-03": 3, "2026-04": 4, "2026-05": 5, "2026-06": 6, "2026-07": 7, "2026-08": 8, "2026-09": 9, "2026-10": 10, "2026-11": 11}}},
    },
}

ONLINE_SHOPPERS_PL = {  # isoc_ec_ib20, I_BLT12, PC_IND, PL, lastTimePeriod=26
    "version": "2.0",
    "class": "dataset",
    "label": "Internet purchases by individuals (2020 onwards)",
    "source": "ESTAT",
    "updated": "2026-04-17T11:00:00+0200",
    "value": {"0": 60.93, "1": 61.17, "2": 64.58, "3": 64.32, "4": 67.41, "5": 69.73},
    "id": ["freq", "ind_type", "indic_is", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 6],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"A": 0}, "label": {"A": "Annual"}}},
        "ind_type": {"label": "Individual type", "category": {"index": {"IND_TOTAL": 0}, "label": {"IND_TOTAL": "All individuals"}}},
        "indic_is": {"label": "Information society indicator", "category": {"index": {"I_BLT12": 0}, "label": {"I_BLT12": "Last online purchase: in the 12 months"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"PC_IND": 0}, "label": {"PC_IND": "Percentage of individuals"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"PL": 0}, "label": {"PL": "Poland"}}},
        "time": {"label": "Time", "category": {"index": {"2020": 0, "2021": 1, "2022": 2, "2023": 3, "2024": 4, "2025": 5}}},
    },
}

# isoc_ec_ib20, 3 indicators x (EU27_2020, PL) x 2020-2025: multi-dimension
# answer with flags (e, b) and missing cells (I_BF_HI is not surveyed every year).
ONLINE_SHOPPERS_MULTI = {
    "version": "2.0",
    "class": "dataset",
    "label": "Internet purchases by individuals (2020 onwards)",
    "source": "ESTAT",
    "updated": "2026-04-17T11:00:00+0200",
    "value": {"0": 53.76, "1": 56.94, "2": 56.02, "3": 58.06, "4": 60.2, "5": 62.35, "6": 46.6, "7": 48.3, "8": 50.91, "9": 49.87, "10": 53.92, "11": 56.59, "12": 64.74, "13": 67.11, "14": 67.95, "15": 69.6, "16": 71.76, "17": 73.56, "18": 60.93, "19": 61.17, "20": 64.58, "21": 64.32, "22": 67.41, "23": 69.73, "24": 16.16, "25": 17.6, "27": 18.98, "29": 20.06, "30": 13.72, "31": 16.3, "33": 18.97, "35": 23.09},
    "status": {"0": "e", "1": "b", "12": "e", "13": "b", "24": "e", "25": "b"},
    "id": ["freq", "ind_type", "indic_is", "unit", "geo", "time"],
    "size": [1, 1, 3, 1, 2, 6],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"A": 0}, "label": {"A": "Annual"}}},
        "ind_type": {"label": "Individual type", "category": {"index": {"IND_TOTAL": 0}, "label": {"IND_TOTAL": "All individuals"}}},
        "indic_is": {"label": "Information society indicator", "category": {"index": {"I_BUY3": 0, "I_BLT12": 1, "I_BF_HI": 2}, "label": {"I_BUY3": "Last online purchase: in the last 3 months", "I_BLT12": "Last online purchase: in the 12 months", "I_BF_HI": "Frequency of online purchases in the last 3 months: 6 times or more"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"PC_IND": 0}, "label": {"PC_IND": "Percentage of individuals"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"EU27_2020": 0, "PL": 1}, "label": {"EU27_2020": "European Union - 27 countries (from 2020)", "PL": "Poland"}}},
        "time": {"label": "Time", "category": {"index": {"2020": 0, "2021": 1, "2022": 2, "2023": 3, "2024": 4, "2025": 5}}},
    },
    "extension": {"status": {"label": {"e": "estimated", "b": "break in time series"}}},
}

UNKNOWN_GEO = {  # sts_trtu_m, G47, geo=XX: Eurostat answers 200 with an empty geo dimension
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 0, 3],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G47": 0}, "label": {"G47": "Retail trade, except of motor vehicles and motorcycles"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {}, "label": {}}},
        "time": {"label": "Time", "category": {"index": {"2026-08": 0, "2026-09": 1, "2026-10": 2}}},
    },
}

# Recorded through the tool itself on 2026-12-02 (same trimming as above).

FOOD_SERVICE_PL = {  # prc_hicp_minr, RCH_A, CP111, PL, lastTimePeriod=18
    "version": "2.0",
    "class": "dataset",
    "label": "Harmonised index of consumer prices (HICP) - ECOICOP ver.2 - indices and rates of change, monthly data",
    "source": "ESTAT",
    "updated": "2026-12-01T11:00:00+0100",
    "value": {"0": 5.9, "1": 5.9, "2": 5.8, "3": 5.6, "4": 5.5, "5": 5.5, "6": 5.5, "7": 5.1, "8": 4.7, "9": 4.6, "10": 4.5, "11": 4.6, "12": 4.6, "13": 4.2, "14": 4.2, "15": 4.0, "16": 3.9},
    "id": ["freq", "unit", "coicop18", "geo", "time"],
    "size": [1, 1, 1, 1, 18],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"RCH_A": 0}, "label": {"RCH_A": "Annual rate of change"}}},
        "coicop18": {"label": "Classification of individual consumption by purpose (COICOP) - 2018", "category": {"index": {"CP111": 0}, "label": {"CP111": "Food and beverage serving services"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"PL": 0}, "label": {"PL": "Poland"}}},
        "time": {"label": "Time", "category": {"index": {"2025-06": 0, "2025-07": 1, "2025-08": 2, "2025-09": 3, "2025-10": 4, "2025-11": 5, "2025-12": 6, "2026-01": 7, "2026-02": 8, "2026-03": 9, "2026-04": 10, "2026-05": 11, "2026-06": 12, "2026-07": 13, "2026-08": 14, "2026-09": 15, "2026-10": 16, "2026-11": 17}}},
    },
}

RETAIL_EL = {  # sts_trtu_m, G47, EL, lastTimePeriod=18: all 'p', newest cell '|C'
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {"0": 98.9, "1": 102.0, "2": 100.2, "3": 100.1, "4": 98.4, "5": 101.2, "6": 100.6, "7": 101.7, "8": 102.4, "9": 103.8, "10": 103.5, "11": 102.0, "12": 105.4, "13": 103.8, "14": 105.2, "15": 106.0, "16": 106.3},
    "status": {"0": "p", "1": "p", "2": "p", "3": "p", "4": "p", "5": "p", "6": "p", "7": "p", "8": "p", "9": "p", "10": "p", "11": "p", "12": "p", "13": "p", "14": "p", "15": "p", "16": "p", "17": "|C"},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 1, 18],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G47": 0}, "label": {"G47": "Retail trade, except of motor vehicles and motorcycles"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"EL": 0}, "label": {"EL": "Greece"}}},
        "time": {"label": "Time", "category": {"index": {"2025-05": 0, "2025-06": 1, "2025-07": 2, "2025-08": 3, "2025-09": 4, "2025-10": 5, "2025-11": 6, "2025-12": 7, "2026-01": 8, "2026-02": 9, "2026-03": 10, "2026-04": 11, "2026-05": 12, "2026-06": 13, "2026-07": 14, "2026-08": 15, "2026-09": 16, "2026-10": 17}}},
    },
    "extension": {"status": {"label": {"p": "provisional", "|C": "|confidential"}}},
}

ONLINE_IE = {  # sts_trtu_m, G4791, IE, lastTimePeriod=18: every cell '|C', no values
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {},
    "status": {"0": "|C", "1": "|C", "2": "|C", "3": "|C", "4": "|C", "5": "|C", "6": "|C", "7": "|C", "8": "|C", "9": "|C", "10": "|C", "11": "|C", "12": "|C", "13": "|C", "14": "|C", "15": "|C", "16": "|C", "17": "|C"},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 1, 18],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G4791": 0}, "label": {"G4791": "Retail sale via mail order houses or via Internet"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"IE": 0}, "label": {"IE": "Ireland"}}},
        "time": {"label": "Time", "category": {"index": {"2025-05": 0, "2025-06": 1, "2025-07": 2, "2025-08": 3, "2025-09": 4, "2025-10": 5, "2025-11": 6, "2025-12": 7, "2026-01": 8, "2026-02": 9, "2026-03": 10, "2026-04": 11, "2026-05": 12, "2026-06": 13, "2026-07": 14, "2026-08": 15, "2026-09": 16, "2026-10": 17}}},
    },
    "extension": {"status": {"label": {"|C": "|confidential"}}},
}

RETAIL_BA_18 = {  # sts_trtu_m, G47, BA, lastTimePeriod=18: the series stopped at 2025-05
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {"0": 141.0},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 1, 18],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G47": 0}, "label": {"G47": "Retail trade, except of motor vehicles and motorcycles"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"BA": 0}, "label": {"BA": "Bosnia and Herzegovina"}}},
        "time": {"label": "Time", "category": {"index": {"2025-05": 0, "2025-06": 1, "2025-07": 2, "2025-08": 3, "2025-09": 4, "2025-10": 5, "2025-11": 6, "2025-12": 7, "2026-01": 8, "2026-02": 9, "2026-03": 10, "2026-04": 11, "2026-05": 12, "2026-06": 13, "2026-07": 14, "2026-08": 15, "2026-09": 16, "2026-10": 17}}},
    },
}

RETAIL_BA_29 = {  # the same series, lastTimePeriod=29 (the tool's second request)
    "version": "2.0",
    "class": "dataset",
    "label": "Turnover and volume of sales in wholesale and retail trade - monthly data",
    "source": "ESTAT",
    "updated": "2026-12-02T11:00:00+0100",
    "value": {"0": 137.3, "1": 138.6, "2": 137.7, "3": 134.8, "4": 134.1, "5": 138.8, "6": 136.8, "7": 136.2, "8": 135.9, "9": 135.8, "10": 140.3, "11": 141.0},
    "id": ["freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time"],
    "size": [1, 1, 1, 1, 1, 1, 29],
    "dimension": {
        "freq": {"label": "Time frequency", "category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "indic_bt": {"label": "Business trend indicator", "category": {"index": {"VOL_SLS": 0}, "label": {"VOL_SLS": "Volume of sales"}}},
        "nace_r2": {"label": "Statistical classification of economic activities in the European Community (NACE Rev. 2)", "category": {"index": {"G47": 0}, "label": {"G47": "Retail trade, except of motor vehicles and motorcycles"}}},
        "s_adj": {"label": "Seasonal adjustment", "category": {"index": {"SCA": 0}, "label": {"SCA": "Seasonally and calendar adjusted data"}}},
        "unit": {"label": "Unit of measure", "category": {"index": {"I21": 0}, "label": {"I21": "Index, 2021=100"}}},
        "geo": {"label": "Geopolitical entity (reporting)", "category": {"index": {"BA": 0}, "label": {"BA": "Bosnia and Herzegovina"}}},
        "time": {"label": "Time", "category": {"index": {"2024-06": 0, "2024-07": 1, "2024-08": 2, "2024-09": 3, "2024-10": 4, "2024-11": 5, "2024-12": 6, "2025-01": 7, "2025-02": 8, "2025-03": 9, "2025-04": 10, "2025-05": 11, "2025-06": 12, "2025-07": 13, "2025-08": 14, "2025-09": 15, "2025-10": 16, "2025-11": 17, "2025-12": 18, "2026-01": 19, "2026-02": 20, "2026-03": 21, "2026-04": 22, "2026-05": 23, "2026-06": 24, "2026-07": 25, "2026-08": 26, "2026-09": 27, "2026-10": 28}}},
    },
}

CTX = ToolContext(agent_id="t", run_id="r", user_id=None, memory=InMemoryStore())


def make_source(*responses: dict | httpx.Response) -> tuple[EurostatSource, list[httpx.Request]]:
    """Source whose HTTP layer serves `responses` in order (the last one repeats)."""
    requests: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)

    return EurostatSource(HttpJson(transport=httpx.MockTransport(handler), retry_delay=0)), requests


def call(source: EurostatSource, payload: dict) -> dict:
    """Run the tool like the agent does (through Tool.run, i.e. JSON-serialised)."""
    return json.loads(source.tools()[0].run(payload, CTX))


def query_of(request: httpx.Request) -> tuple[str, dict[str, str]]:
    return request.url.path.rsplit("/", 1)[-1], dict(request.url.params)


# --- metadata and schema -----------------------------------------------------


def test_source_metadata_and_closed_schema():
    source = EurostatSource()
    assert source.id == "eurostat"
    assert source.kind == SourceKind.statistics
    assert "Eurostat" in source.name
    info = source.info(None, None)
    assert info.status == SourceStatus.ready
    assert info.requires_credentials is False
    assert info.capabilities and info.homepage.startswith("https://")

    [tool] = source.tools()
    assert tool.name == "eurostat_indicator"
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool.name)

    schema = tool.input_schema
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["indicator"]
    assert set(schema["properties"]) == {"indicator", "category", "geo", "periods_back"}
    assert all(prop.get("description") for prop in schema["properties"].values())
    assert schema["properties"]["indicator"]["enum"] == list(INDICATORS)
    assert schema["properties"]["periods_back"]["type"] == "integer"
    category_enum = set(schema["properties"]["category"]["enum"])
    for key, spec in INDICATORS.items():
        assert f"- {key}:" in tool.description
        for name, cat in spec.categories.items():
            assert name in category_enum
            assert f"{name} = {cat.label}" in tool.description
    # ".." only in the documented run notation (2025-01..2025-12), never as a doubled full stop
    assert "2025-01..2025-12" in tool.description
    assert not re.search(r"\D\.\.|\.\.\D", tool.description)
    geo = re.compile(schema["properties"]["geo"]["pattern"])
    assert geo.fullmatch("PL") and geo.fullmatch("EL") and geo.fullmatch("EU27_2020")
    assert not geo.fullmatch("Polska") and not geo.fullmatch("EA20")
    json.dumps(schema)  # provider-serialisable


def test_curated_table_is_consistent():
    for spec in INDICATORS.values():
        assert spec.frequency in ("monthly", "annual")
        assert spec.categories, spec.dataset
        assert spec.category_dim not in spec.filters
        assert "geo" not in spec.filters and "time" not in spec.filters
        codes = [cat.code for cat in spec.categories.values()]
        assert len(codes) == len(set(codes)), spec.dataset


# --- happy paths on real responses -------------------------------------------


def test_retail_online_pl_cuts_unpublished_months_and_flags_provisional():
    source, requests = make_source(RETAIL_ONLINE_PL)
    out = call(source, {"indicator": "retail_sales", "category": "online", "periods_back": 6})

    assert len(requests) == 1  # a 2-month publication lag is within the over-fetch buffer
    dataset, params = query_of(requests[0])
    assert dataset == "sts_trtu_m"
    assert params == {
        "freq": "M", "indic_bt": "VOL_SLS", "s_adj": "SCA", "unit": "I21", "nace_r2": "G4791",
        "geo": "PL", "lastTimePeriod": "12", "format": "JSON", "lang": "EN",
    }

    assert out["source"]["id"] == "eurostat"
    assert out["source"]["kind"] == "statistics"
    assert out["source"]["url"] == "https://ec.europa.eu/eurostat/databrowser/view/sts_trtu_m/default/table"
    data = out["data"]
    # 2026-09 and 2026-10 exist in the dataset but are not yet published for PL/G4791.
    assert data["series"] == [
        {"period": "2026-03", "value": 120.8},
        {"period": "2026-04", "value": 112.7},
        {"period": "2026-05", "value": 117.1},
        {"period": "2026-06", "value": 112.5},
        {"period": "2026-07", "value": 112.8},
        {"period": "2026-08", "value": 113.6},
    ]
    assert data["flags"] == {"provisional": ["2026-07", "2026-08"]}
    assert "missing_periods" not in data
    assert data["unit"] == "Index, 2021=100"
    assert data["seasonal_adjustment"] == "Seasonally and calendar adjusted data"
    assert data["geo"] == "PL" and data["geo_label"] == "Poland"
    assert data["eurostat_category"] == "G4791 – Retail sale via mail order houses or via Internet"
    assert data["dataset_title"].startswith("Turnover and volume of sales")
    assert data["frequency"] == "monthly"
    assert data["updated"] == "2026-12-02"
    notes = " ".join(out["notes"])
    assert "2026-08" in notes and "2026-10" in notes  # series ends before the dataset does
    assert "dane wstępne" in notes
    assert "e-commerce" in notes  # G4791 caveat
    assert "skokowa zmiana poziomu" in notes  # PL fell 11% in 2026-01 with no break flag


def test_consumer_confidence_eu27_uses_default_category_and_normalises_geo():
    source, requests = make_source(CONFIDENCE_EU27)
    out = call(source, {"indicator": "consumer_confidence", "geo": " eu27_2020 ", "periods_back": 6})

    dataset, params = query_of(requests[0])
    assert dataset == "ei_bsco_m"
    assert params["indic"] == "BS-CSMCI"
    assert params["s_adj"] == "SA" and params["unit"] == "BAL"
    assert params["geo"] == "EU27_2020" and params["lastTimePeriod"] == "12"

    data = out["data"]
    assert data["category"] == "confidence"
    assert data["geo_label"] == "European Union - 27 countries (from 2020)"
    assert [p["value"] for p in data["series"]] == [-17.0, -15.2, -15.0, -16.1, -17.3, -16.5]
    assert data["series"][-1]["period"] == "2026-11"
    assert "flags" not in data
    assert out["source"]["url"].endswith("/ei_bsco_m/default/table")


def test_inflation_clothing_pl_has_no_seasonal_adjustment_label():
    source, requests = make_source(HICP_CLOTHING_PL)
    out = call(source, {"indicator": "inflation", "category": "clothing_footwear", "periods_back": 6})

    dataset, params = query_of(requests[0])
    assert dataset == "prc_hicp_minr"
    assert params["coicop18"] == "CP03" and params["unit"] == "RCH_A"

    data = out["data"]
    assert [p["period"] for p in data["series"]] == ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]
    assert [p["value"] for p in data["series"]] == [-3.5, -3.2, -3.7, -2.9, -3.5, -3.8]
    assert data["unit"] == "Annual rate of change"
    assert "seasonal_adjustment" not in data
    assert any("2026-11" in note for note in out["notes"])


def test_online_shoppers_annual_returns_all_available_years():
    source, requests = make_source(ONLINE_SHOPPERS_PL)
    out = call(source, {"indicator": "online_shoppers"})

    dataset, params = query_of(requests[0])
    assert dataset == "isoc_ec_ib20"
    assert params["indic_is"] == "I_BLT12"
    assert params["ind_type"] == "IND_TOTAL" and params["unit"] == "PC_IND"
    assert params["geo"] == "PL" and params["lastTimePeriod"] == "26"  # 24 years + buffer

    data = out["data"]
    assert data["frequency"] == "annual"
    assert data["series"] == [
        {"period": "2020", "value": 60.93},
        {"period": "2021", "value": 61.17},
        {"period": "2022", "value": 64.58},
        {"period": "2023", "value": 64.32},
        {"period": "2024", "value": 67.41},
        {"period": "2025", "value": 69.73},
    ]
    assert any("Zwrócono 6 z 24 żądanych okresów (2020–2025)" in note for note in out["notes"])
    assert len(requests) == 1  # the dataset itself is short (2020+): asking again would not help


def test_series_with_gaps_and_flags_from_multi_dimension_answer():
    source, _ = make_source(ONLINE_SHOPPERS_MULTI)
    out = call(source, {"indicator": "online_shoppers", "category": "frequent", "geo": "EU27_2020"})

    data = out["data"]
    assert data["series"] == [
        {"period": "2020", "value": 16.16},
        {"period": "2021", "value": 17.6},
        {"period": "2023", "value": 18.98},
        {"period": "2025", "value": 20.06},
    ]
    assert data["missing_periods"] == ["2022", "2024"]
    assert data["flags"] == {"estimated": ["2020"], "break in time series": ["2021"]}
    notes = " ".join(out["notes"])
    assert "missing_periods" in notes
    assert "wartość szacunkowa" in notes and "przerwa w szeregu" in notes


def test_series_feeds_calculate_trend_directly():
    source, _ = make_source(RETAIL_ONLINE_PL)
    series = call(source, {"indicator": "retail_sales", "category": "online", "periods_back": 6})["data"]["series"]
    assert all(set(point) == {"period", "value"} for point in series)
    trend = json.loads(calculate_trend.run({"label": "e-commerce PL", "series": series}, CTX))
    assert trend["points"] == 6
    assert trend["last"] == {"period": "2026-08", "value": 113.6}


def test_lenient_spelling_maps_to_the_canonical_query_and_is_cached():
    source, requests = make_source(RETAIL_ONLINE_PL)
    a = call(source, {"indicator": "Retail_Sales", "category": "ONLINE", "geo": " pl ", "periods_back": "6"})
    b = call(source, {"indicator": "retail_sales", "category": "online", "periods_back": 6.0})
    c = call(source, {"indicator": "retail-sales", "category": " Online ", "periods_back": "6"})
    assert a["data"] == b["data"] == c["data"]
    assert len(requests) == 1  # identical query served from the HttpJson cache
    _, params = query_of(requests[0])
    assert params["nace_r2"] == "G4791" and params["geo"] == "PL" and params["lastTimePeriod"] == "12"


def test_food_service_inflation_for_a_cafe():
    source, requests = make_source(FOOD_SERVICE_PL)
    out = call(source, {"indicator": "inflation", "category": "food_service", "periods_back": 12})

    dataset, params = query_of(requests[0])
    assert dataset == "prc_hicp_minr"
    assert params["coicop18"] == "CP111" and params["unit"] == "RCH_A" and params["lastTimePeriod"] == "18"
    data = out["data"]
    assert data["eurostat_category"] == "CP111 – Food and beverage serving services"
    assert "kawiarnie" in data["category_label"]
    assert [p["value"] for p in data["series"]] == [5.5, 5.5, 5.1, 4.7, 4.6, 4.5, 4.6, 4.6, 4.2, 4.2, 4.0, 3.9]
    assert (data["series"][0]["period"], data["series"][-1]["period"]) == ("2025-11", "2026-10")


def test_all_provisional_series_gets_one_flag_range_and_skips_confidential_tail():
    source, requests = make_source(RETAIL_EL)
    out = call(source, {"indicator": "retail_sales", "geo": "el", "periods_back": 12})

    assert len(requests) == 1
    data = out["data"]
    assert len(data["series"]) == 12
    assert (data["series"][0]["period"], data["series"][-1]["period"]) == ("2025-10", "2026-09")
    # One run instead of 12 separate periods; the newest '|C' cell (2026-10) has no value, so it is
    # outside the window and must not surface as a bogus "C" flag.
    assert data["flags"] == {"provisional": ["2025-10..2026-09"]}
    assert "missing_periods" not in data
    notes = " ".join(out["notes"])
    assert "provisional = dane wstępne" in notes
    assert "Seria kończy się na 2026-09" in notes and "2026-10" in notes


def test_confidential_cell_inside_the_window_is_labelled_and_splits_the_run():
    doc = copy.deepcopy(RETAIL_EL)  # move the served '|C' status from 2026-10 to 2026-03
    del doc["value"]["10"]
    doc["status"]["10"] = "|C"
    out = call(make_source(doc)[0], {"indicator": "retail_sales", "geo": "EL", "periods_back": 12})

    data = out["data"]
    assert data["flags"] == {"provisional": ["2025-10..2026-02", "2026-04..2026-09"], "confidential": ["2026-03"]}
    assert data["missing_periods"] == ["2026-03"]
    assert "2026-03" not in [p["period"] for p in data["series"]]
    assert "confidential = dane poufne" in " ".join(out["notes"])


def test_stalled_series_is_fetched_again_and_marked_stale():
    # BA retail stopped at 2025-05 while the dataset runs to 2026-10 (17 months of lag),
    # so lastTimePeriod=18 only reaches its last value: the tool asks again for 12 + 17.
    source, requests = make_source(RETAIL_BA_18, RETAIL_BA_29)
    payload = {"indicator": "retail_sales", "geo": "BA", "periods_back": 12}
    out = call(source, payload)

    assert [query_of(r)[1]["lastTimePeriod"] for r in requests] == ["18", "29"]
    series = out["data"]["series"]
    assert len(series) == 12
    assert series[0] == {"period": "2024-06", "value": 137.3}
    assert series[-1] == {"period": "2025-05", "value": 141.0}
    notes = " ".join(out["notes"])
    assert "Uwaga: seria kończy się na 2025-05" in notes and "2026-10" in notes
    assert "nie są jeszcze opublikowane" not in notes  # not a normal publication lag
    assert "Zwrócono" not in notes  # the full window came back
    call(source, payload)
    assert len(requests) == 2  # both answers are cached


def test_long_flag_lists_keep_the_newest_entries():
    # Real answer layout, synthetic flags: 36 months with every other one estimated.
    doc = copy.deepcopy(RETAIL_ONLINE_PL)
    months = [f"{2023 + (10 + m) // 12}-{(10 + m) % 12 + 1:02d}" for m in range(36)]  # 2023-11..2026-10
    doc["size"][-1] = len(months)
    doc["dimension"]["time"]["category"]["index"] = {p: i for i, p in enumerate(months)}
    doc["value"] = {str(i): 100.0 + i for i in range(len(months))}
    doc["status"] = {str(i): "e" for i in range(0, len(months), 2)}
    out = call(make_source(doc)[0], {"indicator": "retail_sales", "category": "online", "periods_back": 30})

    estimated = out["data"]["flags"]["estimated"]
    assert estimated == [months[i] for i in range(6, 36, 2)][-12:]  # 15 flagged, newest 12 kept
    assert any("skrócono do 12 najnowszych" in note for note in out["notes"])


def test_absent_dimension_label_is_left_out_not_null():
    doc = copy.deepcopy(RETAIL_ONLINE_PL)
    at = doc["id"].index("s_adj")  # size-1 dimension: dropping it keeps the flat index layout
    del doc["id"][at], doc["size"][at]
    del doc["dimension"]["s_adj"]
    out = call(make_source(doc)[0], {"indicator": "retail_sales", "category": "online", "periods_back": 6})
    assert "seasonal_adjustment" not in out["data"]
    assert None not in out["data"].values()


# --- JSON-stat parser --------------------------------------------------------


def test_jsonstat_reads_multi_dimension_cells_flags_and_gaps():
    table = JsonStat(ONLINE_SHOPPERS_MULTI)
    assert table.ids == ["freq", "ind_type", "indic_is", "unit", "geo", "time"]
    assert table.codes["geo"] == ["EU27_2020", "PL"]
    base = {"freq": "A", "ind_type": "IND_TOTAL", "unit": "PC_IND"}
    assert table.cell({**base, "indic_is": "I_BLT12", "geo": "PL", "time": "2025"}) == (69.73, None)
    assert table.cell({**base, "indic_is": "I_BUY3", "geo": "EU27_2020", "time": "2020"}) == (53.76, "e")
    assert table.cell({**base, "indic_is": "I_BF_HI", "geo": "PL", "time": "2022"}) == (None, None)
    assert table.cell({**base, "indic_is": "I_BF_HI", "geo": "DE", "time": "2022"}) == (None, None)

    assert table.series({"indic_is": "I_BUY3", "geo": "PL"}) == [
        ("2020", 46.6, None), ("2021", 48.3, None), ("2022", 50.91, None),
        ("2023", 49.87, None), ("2024", 53.92, None), ("2025", 56.59, None),
    ]
    assert table.series({"indic_is": "I_BUY3", "geo": "DE"}) == []  # code not in the answer
    with pytest.raises(ValueError):
        table.series({"indic_is": "I_BUY3"})  # geo is ambiguous
    assert table.flag_labels["e"] == "estimated"


def test_jsonstat_handles_dense_values_list_index_and_single_status():
    # Generic JSON-stat 2.0 variants that Eurostat does not use but the format allows.
    table = JsonStat({
        "id": ["unit", "geo", "time"],
        "size": [1, 2, 2],
        "dimension": {
            "unit": {"category": {"label": {"PC": "Percent"}}},  # single category, no index
            "geo": {"category": {"index": ["PL", "DE"]}},
            "time": {"category": {"index": {"2025": 1, "2024": 0}}},
        },
        "value": [1.5, None, 3, 4.25],
        "status": "e",
    })
    assert table.series({"geo": "PL"}) == [("2024", 1.5, "e"), ("2025", None, "e")]
    assert table.series({"geo": "DE"}) == [("2024", 3.0, "e"), ("2025", 4.25, "e")]


@pytest.mark.parametrize(
    "status, codes",
    [
        (None, []), ("", []), ("p", ["p"]), ("bp", ["b", "p"]), ("pp", ["p"]),
        ("|C", ["|C"]), ("p|C", ["p", "|C"]), ("e |C", ["e", "|C"]),
    ],
)
def test_status_strings_split_observation_flags_from_confidentiality(status, codes):
    assert _flag_codes(status) == codes


def test_flag_labels_drop_the_confidentiality_bar():
    served = JsonStat(RETAIL_EL)  # extension labels: {"p": "provisional", "|C": "|confidential"}
    assert served.flag_label("|C") == "confidential"
    assert served.flag_label("p") == "provisional"
    plain = JsonStat(CONFIDENCE_EU27)  # no status labels in the answer: built-in fallbacks
    assert plain.flag_label("|C") == "confidential" and plain.flag_label("e") == "estimated"
    assert plain.flag_label("x") == "x"


@pytest.mark.parametrize(
    "doc",
    [
        "not json-stat",
        {},
        {"error": {"status": 400, "label": "bad request"}},
        {"id": ["geo"], "size": [2], "dimension": {"geo": {"category": {"index": ["PL"]}}}},  # size mismatch
        {"id": ["geo", "time"], "size": [1], "dimension": {}},
    ],
)
def test_jsonstat_rejects_malformed_documents(doc):
    with pytest.raises(ToolError, match="JSON-stat"):
        JsonStat(doc)


# --- errors the model can act on ----------------------------------------------


def test_unknown_geo_gives_actionable_error():
    source, requests = make_source(UNKNOWN_GEO)
    with pytest.raises(ToolError, match="geo=XX") as err:
        call(source, {"indicator": "retail_sales", "geo": "XX"})
    assert "EU27_2020" in str(err.value) and "EL" in str(err.value)
    assert query_of(requests[0])[1]["geo"] == "XX"


def test_category_without_data_for_country_suggests_alternatives():
    no_values = {**RETAIL_ONLINE_PL, "value": {}, "status": {}}  # same answer, no published cells
    source, _ = make_source(no_values)
    with pytest.raises(ToolError, match="retail_sales/online") as err:
        call(source, {"indicator": "retail_sales", "category": "online"})
    assert "total" in str(err.value) and "EU27_2020" in str(err.value)
    assert "periods_back" in str(err.value)  # a stopped series may sit further back


def test_confidential_series_error_says_why():
    source, requests = make_source(ONLINE_IE)
    with pytest.raises(ToolError, match="poufne") as err:
        call(source, {"indicator": "retail_sales", "category": "online", "geo": "IE", "periods_back": 12})
    assert "confidential" in str(err.value) and "EU27_2020" in str(err.value)
    assert "periods_back" not in str(err.value)  # more history would not help
    assert len(requests) == 1


def test_dataset_shape_change_becomes_polish_tool_error():
    doc = copy.deepcopy(HICP_CLOTHING_PL)  # simulate a new, unfiltered dimension with two categories
    doc["id"].insert(1, "s_adj")
    doc["size"].insert(1, 2)
    doc["dimension"]["s_adj"] = {"label": "Seasonal adjustment", "category": {"index": {"NSA": 0, "SA": 1}}}
    source, _ = make_source(doc)
    with pytest.raises(ToolError, match="zmienił strukturę zbioru prc_hicp_minr"):
        call(source, {"indicator": "inflation", "category": "clothing_footwear"})


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({}, "indicator"),
        ({"indicator": "gdp"}, "retail_sales"),
        ({"indicator": "consumer_confidence", "category": "online"}, "confidence"),
        ({"indicator": "retail_sales", "geo": "Polska"}, "EU27_2020"),
        ({"indicator": "retail_sales", "geo": 616}, "EU27_2020"),
        ({"indicator": "retail_sales", "periods_back": 0}, "periods_back"),
        ({"indicator": "retail_sales", "periods_back": 500}, "periods_back"),
        ({"indicator": "retail_sales", "periods_back": "dużo"}, "periods_back"),
        ({"indicator": "retail_sales", "periods_back": True}, "periods_back"),
        ({"indicator": "retail_sales", "periods_back": "²"}, "periods_back"),  # isdigit() but not int()-able
        ({"indicator": "retail_sales", "geo": "UE-28"}, "EU27_2020"),
        ({"indicator": "retail_sales", "country": "DE"}, "country"),
    ],
)
def test_invalid_input_is_rejected_before_any_request(payload, fragment):
    source, requests = make_source(RETAIL_ONLINE_PL)
    with pytest.raises(ToolError, match=fragment):
        call(source, payload)
    assert requests == []


@pytest.mark.parametrize(
    "raw, code, has_note",
    [
        (None, "PL", False), ("de", "DE", False), ("gr", "EL", True), ("GB", "UK", True),
        ("eu", "EU27_2020", True), (" eu27_2020 ", "EU27_2020", False),
        # Polish "UE" would otherwise pass as a country code and cost a request for nothing
        ("UE", "EU27_2020", True), ("ue27", "EU27_2020", True), ("EU-27", "EU27_2020", True),
        ("eu 27 2020", "EU27_2020", True),
    ],
)
def test_geo_aliases(raw, code, has_note):
    geo, note = _normalize_geo(raw)
    assert geo == code
    assert bool(note) is has_note


@pytest.mark.parametrize(
    "body, fragment",
    [({"error": {"status": 400, "label": "Invalid filter"}}, "zwrócił błąd"), ({"warning": "busy"}, "JSON-stat")],
)
def test_non_jsonstat_answer_becomes_tool_error(body, fragment):
    source, _ = make_source(body)
    with pytest.raises(ToolError, match=fragment):
        call(source, {"indicator": "retail_sales"})


def test_http_failure_becomes_tool_error_with_dataset_label():
    source, requests = make_source(httpx.Response(503), httpx.Response(503))
    with pytest.raises(ToolError, match=r"Eurostat \(prc_hicp_minr\).*503"):
        call(source, {"indicator": "inflation"})
    assert len(requests) == 2  # HttpJson retried once
