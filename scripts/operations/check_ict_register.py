"""Validate the FarDb ICT services register and report concentration signals."""

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTER = Path("docs/operations/ict-third-party-register.json")


# ISO 3166-1 assigned alpha-2 codes, from the system iso-codes dataset.
COUNTRY_CODES = frozenset(
    (
        "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN "
        "BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ "
        "DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL "
        "GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM "
        "JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME "
        "MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP "
        "NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD "
        "SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO "
        "TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW "
    ).split()
)


class RegisterError(ValueError):
    """A bounded diagnostic composed from validated IDs and fixed field names."""


def unique_object(pairs: list[tuple]) -> dict:
    """Reject ambiguous duplicate JSON keys."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise RegisterError("Duplicate JSON field")
        result[key] = value
    return result


def load_record(path: Path) -> tuple[dict, bytes]:
    """Read bounded JSON files contained within this repository."""
    resolved = (ROOT / path).resolve()
    if not resolved.is_relative_to(ROOT) or resolved.stat().st_size > 1_048_576:
        raise RegisterError("Record outside repository or too large")
    with resolved.open("rb") as stream:
        content = stream.read(1_048_577)
    if len(content) > 1_048_576:
        raise RegisterError("Record too large")
    record = json.loads(content, object_pairs_hook=unique_object)
    if not isinstance(record, dict):
        raise RegisterError("Record must be an object")
    return record, content


def verify_receipt(exit_plan: dict, service_id: str) -> None:
    """Bind a tested exit to a passed, dated receipt and the exact procedure."""
    evidence = exit_plan.get("evidence")
    if not isinstance(evidence, dict):
        raise RegisterError(f"{service_id}: missing receipt reference")
    receipt_path = Path(text_field(evidence, "path"))
    if receipt_path.is_absolute():
        raise RegisterError(f"{service_id}: receipt path must be repository-relative")
    receipt, content = load_record(receipt_path)
    if hashlib.sha256(content).hexdigest() != evidence.get("sha256"):
        raise RegisterError(f"{service_id}: receipt hash mismatch")
    procedure = exit_plan["alternative"] + "\n" + exit_plan["steps"]
    expected = hashlib.sha256(procedure.encode()).hexdigest()
    if (
        receipt.get("service_id") != service_id
        or receipt.get("result") != "passed"
        or receipt.get("procedure_sha256") != expected
    ):
        raise RegisterError(f"{service_id}: receipt scope mismatch")
    executed = datetime.fromisoformat(text_field(receipt, "executed_at").replace("Z", "+00:00"))
    if executed.utcoffset() is None or executed > datetime.now(timezone.utc):
        raise RegisterError(f"{service_id}: invalid receipt timestamp")


def text_field(record: dict, name: str) -> str:
    """Require a nonempty, single-line field."""
    value = record.get(name)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise RegisterError(f"Invalid or missing {name}")
    return value


def exit_warning(service: dict, service_id: str) -> str | None:
    """Validate the exit plan and signal missing exercise evidence."""
    exit_plan = service.get("exit")
    if not isinstance(exit_plan, dict):
        raise RegisterError(f"{service_id}: missing exit plan")
    for field in ("alternative", "steps"):
        text_field(exit_plan, field)
    verification = text_field(exit_plan, "verification")
    if verification == "tested":
        verify_receipt(exit_plan, service_id)
    elif verification == "pending":
        return f"{service_id}: exit exercise pending"
    else:
        raise RegisterError(f"{service_id}: unknown exit verification status")
    return None


def declared_countries(service: dict, service_id: str) -> list[str]:
    """Validate declared country code syntax."""
    countries = service.get("countries")
    if not isinstance(countries, list) or any(
        not isinstance(country, str) or country not in COUNTRY_CODES for country in countries
    ):
        raise RegisterError(f"{service_id}: invalid country codes")
    return countries


def validate_service(service: dict, seen: set[str]) -> tuple[str, str, str, list[str]]:
    """Validate one service independently of concentration grouping."""
    if not isinstance(service, dict):
        raise RegisterError("Service must be an object")
    service_id = text_field(service, "id")
    if not re.fullmatch(r"[a-z0-9-]+", service_id) or service_id in seen:
        raise RegisterError("Invalid or duplicate service ID")
    seen.add(service_id)
    for field in ("function", "source", "owner"):
        text_field(service, field)
    vendor = text_field(service, "vendor_group").strip().casefold()
    plane = text_field(service, "control_plane").strip().casefold()
    for field in ("critical", "commercial", "countries_verified", "upstream_verified"):
        if type(service.get(field)) is not bool:
            raise RegisterError(f"{service_id}: classifications must be boolean")
    upstream = service.get("upstream_vendor_groups")
    if not isinstance(upstream, list):
        raise RegisterError(f"{service_id}: missing upstream inventory")
    for group in upstream:
        text_field({"group": group}, "group")
    return service_id, vendor, plane, declared_countries(service, service_id)


def service_findings(service: dict, seen: set[str], groups: dict) -> list[str]:
    """Collect one service's readiness gaps and declared shared dependencies."""
    warnings = []
    service_id, vendor, plane, countries = validate_service(service, seen)
    if not countries or not service["countries_verified"]:
        warnings.append(f"{service_id}: deployment and data-location countries unverified")
    if not service["upstream_verified"]:
        warnings.append(f"{service_id}: upstream providers unverified")
    if service["critical"] or "exit" in service:
        warning = exit_warning(service, service_id)
        if warning:
            warnings.append(warning)
    if not service["critical"]:
        return warnings
    groups["vendor group", vendor].add(service_id)
    groups["control plane", plane].add(service_id)
    for group in service["upstream_vendor_groups"]:
        groups["vendor group", group.strip().casefold()].add(service_id)
    for country in countries:
        groups["country", country].add(service_id)
    return warnings


def findings(register: dict) -> list[str]:
    """Fail malformed inventory and flag risks using declared service data."""
    if type(register.get("schema_version")) is not int or register["schema_version"] != 1:
        raise RegisterError("Unsupported register schema")
    services = register.get("services")
    if not isinstance(services, list) or not services:
        raise RegisterError("Register must contain services")
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    seen: set[str] = set()
    warnings = []
    for service in services:
        warnings.extend(service_findings(service, seen, groups))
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
        register, _ = load_record(args.register)
        warnings = findings(register)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        diagnostic = str(exc)[:200] if isinstance(exc, RegisterError) else type(exc).__name__
        print(f"Invalid ICT register: {diagnostic}", file=sys.stderr)
        return 1
    for message in warnings:
        print("::warning::" + message.replace("%", "%25"))
    print(f"ICT register validated with {len(warnings)} review flag(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
