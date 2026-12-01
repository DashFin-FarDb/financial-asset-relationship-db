"""Validate the FarDb ICT services register and report concentration signals."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

REGISTER = Path("docs/operations/ict-third-party-register.json")


def text_field(record: dict, name: str) -> str:
    """Require a nonempty, single-line field."""
    value = record.get(name)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"Invalid or missing {name}")
    return value


def exit_warning(service: dict, service_id: str) -> str | None:
    """Validate the exit plan and signal missing exercise evidence."""
    exit_plan = service.get("exit")
    if not isinstance(exit_plan, dict):
        raise ValueError(f"{service_id}: missing exit plan")
    for field in ("alternative", "steps"):
        text_field(exit_plan, field)
    verification = text_field(exit_plan, "verification")
    if verification == "tested":
        text_field(exit_plan, "evidence")
    elif verification == "pending":
        return f"{service_id}: exit exercise pending"
    else:
        raise ValueError(f"{service_id}: unknown exit verification status")
    return None


def declared_countries(service: dict, service_id: str) -> list[str]:
    """Validate declared country code syntax."""
    countries = service.get("countries")
    if not isinstance(countries, list) or any(
        not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country) for country in countries
    ):
        raise ValueError(f"{service_id}: invalid country codes")
    return countries


def findings(register: dict) -> list[str]:
    """Fail malformed inventory and flag risks using declared service data."""
    if register.get("schema_version") != 1:
        raise ValueError("Unsupported register schema")
    services = register.get("services")
    if not isinstance(services, list) or not services:
        raise ValueError("Register must contain services")
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    seen = set()
    warnings = []
    for service in services:
        service_id = text_field(service, "id")
        if not re.fullmatch(r"[a-z0-9-]+", service_id) or service_id in seen:
            raise ValueError("Invalid or duplicate service ID")
        seen.add(service_id)
        for field in ("function", "source", "owner"):
            text_field(service, field)
        vendor = text_field(service, "vendor_group").strip().casefold()
        plane = text_field(service, "control_plane").strip().casefold()
        if type(service.get("critical")) is not bool or type(service.get("commercial")) is not bool:
            raise ValueError(f"{service_id}: risk classification must be boolean")
        countries = declared_countries(service, service_id)
        if not service["critical"]:
            continue
        warning = exit_warning(service, service_id)
        if warning:
            warnings.append(warning)
        if not countries:
            warnings.append(f"{service_id}: deployment and data-location countries unverified")
        groups["vendor group", vendor].add(service_id)
        groups["control plane", f"{vendor}/{plane}"].add(service_id)
        for country in countries:
            groups["country", country].add(service_id)
    for (dimension, value), members in sorted(groups.items()):
        if len(members) >= 2:
            warnings.append(f"Concentration by {dimension} {value}: {', '.join(sorted(members))}")
    return sorted(warnings)


def main() -> int:
    """Emit safe workflow warnings and fail invalid register data."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("register", type=Path, nargs="?", default=REGISTER)
    args = parser.parse_args()
    try:
        warnings = findings(json.loads(args.register.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"Invalid ICT register: {exc}")
        return 1
    for message in warnings:
        print("::warning::" + message.replace("%", "%25"))
    print(f"ICT register validated with {len(warnings)} review flag(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
