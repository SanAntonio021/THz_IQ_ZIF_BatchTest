"""Network discovery helpers shared with the existing instrument drivers."""

from .drivers import (
    DiscoveredInstrument,
    classify_idn,
    discover_instruments,
    expand_scan_targets,
    get_local_subnets,
    identify_instrument,
    probe_instrument,
    query_sg_multiplier,
)


def scan(subnet, port=5025, on_found=None, stop_event=None, simulate=False):
    return discover_instruments(
        subnet,
        default_port=port,
        simulate=simulate,
        on_found=on_found,
        stop_evt=stop_event,
    )


def beep(ip, port=5025, simulate=False):
    return identify_instrument(ip, port, simulate=simulate)

__all__ = [
    "DiscoveredInstrument",
    "beep",
    "classify_idn",
    "discover_instruments",
    "expand_scan_targets",
    "get_local_subnets",
    "identify_instrument",
    "probe_instrument",
    "query_sg_multiplier",
    "scan",
]
