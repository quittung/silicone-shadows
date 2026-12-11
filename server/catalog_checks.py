"""Consistency checks for size measurements in the Fantasy Toybox catalog."""

import json
import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


MEASUREMENTS = {"len": "length", "circ": "circumference", "wcirc": "widest"}
GIRTHS = ("circ", "wcirc")
# Findings checked by hand and found correct, e.g. a toy that really tapers.
CONFIRMED = Path(__file__).with_name("catalog_confirmed.json")
# Matches the "possibly non-uniform" tolerance in static/size-scaling.js.
PROPORTION_TOLERANCE = 0.15
# Decreases up to the catalog's quarter-inch rounding are not reported.
ROUNDING = 0.25
# Typical toys have a circumference near their length; eggs and plugs are
# naturally wider.
IMPLAUSIBLE_GIRTH_RATIO = 2.5
WIDE_PRODUCT_TYPES = {"OviAndEgg", "Plug"}


@dataclass
class Finding:
    check: str
    product_id: int
    vendor: str
    name: str
    sizes: list[str]
    detail: str
    # The listed sizes probably carry one wrong value, so size comparisons
    # should leave them out.
    wrong_value: bool = False
    # Catalog values the finding points at, as [size label, field] pairs (see
    # Lead), so reports can highlight them.
    suspect: list[list[str]] = field(default_factory=list)
    compared: list[list[str]] = field(default_factory=list)


@dataclass
class Lead:
    """What a check reports about one product."""

    sizes: list[str]
    detail: str
    # (size label, field) pairs: the values that look wrong, and the values they
    # are judged against. Fields are size keys (len, circ, wcirc, sl, sc); the
    # product's widest-point label is ("", "wl").
    suspect: list[tuple[str, str]] = field(default_factory=list)
    compared: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    explanation: str
    run: Callable
    wrong_value: bool = False
    # Whether contributors see the finding in the editor and moderation page:
    # it makes measurements less trustworthy or sizes impossible to tell apart.
    # The others only concern catalog upkeep.
    for_contributors: bool = True


def number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def label(size: dict) -> str:
    return str(size.get("ShortLabel") or size.get("sl") or "?")


def inches(value: float) -> str:
    return f"{value:g}"


def length_inversions(sizes: list[dict]):
    """Neighbouring sizes, by size code, where the larger size is shorter."""
    if not all(number(size.get("sc")) for size in sizes):
        return
    ordered = [
        size
        for size in sorted(sizes, key=lambda size: size["sc"])
        if number(size.get("len"))
    ]
    for smaller, larger in zip(ordered, ordered[1:]):
        if larger["len"] < smaller["len"]:
            yield smaller, larger


def by_length(sizes: list[dict]) -> list[dict]:
    """Sizes in length order, or none when the lengths contradict the size order."""
    if any(length_inversions(sizes)):
        return []
    return sorted(
        (size for size in sizes if number(size.get("len"))),
        key=lambda size: size["len"],
    )


def deviation(smaller: dict, larger: dict, girth: str) -> float | None:
    """How far girth growth differs from length growth between two sizes."""
    lengths = number(smaller.get("len")), number(larger.get("len"))
    girths = number(smaller.get(girth)), number(larger.get(girth))
    if not all(lengths) or not all(girths):
        return None
    return (girths[1] / girths[0]) / (lengths[1] / lengths[0]) - 1


def pi_multiples(values: list[float]) -> bool:
    """Whether every value is pi times a one-decimal number, e.g. 21.99 = pi x 7.0."""
    return bool(values) and all(
        abs(value / math.pi * 10 - round(value / math.pi * 10)) < 0.03
        and abs(value * 4 - round(value * 4)) > 0.02
        for value in values
    )


def missing_size_code(product: dict, sizes: list[dict]):
    for size in sizes:
        if number(size.get("sc")) is None:
            yield Lead(
                [label(size)], f"{label(size)} has no size code", [(label(size), "sc")]
            )


def invalid_values(product: dict, sizes: list[dict]):
    for size in sizes:
        for key, name in MEASUREMENTS.items():
            value = size.get(key)
            if value is not None and number(value) is None:
                yield Lead(
                    [label(size)],
                    f"{label(size)} {name} is {value!r}",
                    [(label(size), key)],
                )


def duplicate_labels(product: dict, sizes: list[dict]):
    named: dict[str, list[str]] = {}
    for size in sizes:
        named.setdefault(str(size.get("sl")), []).append(label(size))
    for name, labels in named.items():
        if len(labels) > 1:
            yield Lead(
                labels,
                (
                    f"{' and '.join(labels)} share the full size name “{name}”, so "
                    "they count as one size and cannot get separate outlines"
                    if len(set(labels)) == len(labels)
                    else f"“{name}” is listed {len(labels)} times"
                ),
                [(size_label, "sl") for size_label in labels],
            )


def identical_sizes(product: dict, sizes: list[dict]):
    groups: dict[tuple, list[str]] = {}
    for size in sizes:
        values = tuple(number(size.get(key)) for key in MEASUREMENTS)
        # A length alone is not enough: sizes may differ in girth the catalog omits.
        if values[0] and any(values[1:]):
            groups.setdefault(values, []).append(label(size))
    for values, labels in groups.items():
        if len(labels) > 1:
            shown = " / ".join(inches(value) if value else "–" for value in values)
            yield Lead(
                labels,
                f"{' and '.join(labels)} share every measurement ({shown})",
                [
                    (size_label, key)
                    for size_label in labels
                    for key, value in zip(MEASUREMENTS, values)
                    if value
                ],
            )


def size_order(product: dict, sizes: list[dict]):
    """Lengths that drop as the size code grows, or girths that drop as length grows."""
    for smaller, larger in length_inversions(sizes):
        pair = [label(smaller), label(larger)]
        yield Lead(
            pair,
            (
                f"length drops from {inches(smaller['len'])} ({label(smaller)}) "
                f"to {inches(larger['len'])} ({label(larger)})"
            ),
            [(size_label, "len") for size_label in pair],
        )
    ordered = by_length(sizes)
    for girth in GIRTHS:
        measured = [size for size in ordered if number(size.get(girth))]
        for smaller, larger in zip(measured, measured[1:]):
            if (
                larger["len"] > smaller["len"]
                and smaller[girth] - larger[girth] > ROUNDING
            ):
                pair = [label(smaller), label(larger)]
                yield Lead(
                    pair,
                    (
                        f"{MEASUREMENTS[girth]} drops from {inches(smaller[girth])} "
                        f"({label(smaller)}) to {inches(larger[girth])} ({label(larger)}) "
                        "although the length grows"
                    ),
                    [(size_label, girth) for size_label in pair],
                    [(size_label, "len") for size_label in pair],
                )


def narrow_knot(product: dict, sizes: list[dict]):
    """Sizes whose knot is narrower than the normal circumference. Only a knot is
    wider by nature; other named features (medial ring, head) can be narrower."""
    if str(product.get("sz", {}).get("wl") or "").casefold() != "knot":
        return
    both = [
        size for size in sizes if number(size.get("circ")) and number(size.get("wcirc"))
    ]
    over = [size for size in both if size["circ"] > size["wcirc"]]
    if not over:
        return
    labels = [label(size) for size in over]
    names = (
        labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"
    )
    yield Lead(
        labels,
        f"{names} {'has' if len(labels) == 1 else 'have'} a knot narrower than the "
        "normal circumference",
        [(size_label, girth) for size_label in labels for girth in GIRTHS],
        [(label(size), girth) for size in both if size not in over for girth in GIRTHS],
    )


def implausible_girth(product: dict, sizes: list[dict]):
    if product.get("pt") in WIDE_PRODUCT_TYPES:
        return
    measured = [
        size for size in sizes if number(size.get("len")) and number(size.get("circ"))
    ]
    if not measured:
        return
    ratio = statistics.median(size["circ"] / size["len"] for size in measured)
    if ratio <= IMPLAUSIBLE_GIRTH_RATIO:
        return
    circumferences = [size["circ"] for size in measured]
    if pi_multiples(circumferences):
        factors = ", ".join(
            inches(round(value / math.pi, 1)) for value in circumferences
        )
        explanation = f"all values are π × ({factors})"
    else:
        explanation = f"read as centimetres, {ratio / 2.54:.1f}×"
    yield Lead(
        [label(size) for size in measured],
        f"circumference is {ratio:.1f}× the length; {explanation}",
        [(label(size), "circ") for size in measured],
        [(label(size), "len") for size in measured],
    )


def proportion_outlier(product: dict, sizes: list[dict]):
    ordered = by_length(sizes)
    for before, size, after in zip(ordered, ordered[1:], ordered[2:]):
        breaks = []
        broken = []
        for girth in GIRTHS:
            into, out_of, around = (
                deviation(before, size, girth),
                deviation(size, after, girth),
                deviation(before, after, girth),
            )
            if (
                None not in (into, out_of, around)
                and abs(into) >= PROPORTION_TOLERANCE
                and abs(out_of) >= PROPORTION_TOLERANCE
                and abs(around) < PROPORTION_TOLERANCE
            ):
                breaks.append(
                    f"{MEASUREMENTS[girth]} {inches(size[girth])} "
                    f"({into:+.0%} then {out_of:+.0%})"
                )
                broken.append(girth)
        if breaks:
            yield Lead(
                [label(size)],
                (
                    f"{label(size)} {' and '.join(breaks)} breaks the proportions shared by "
                    f"{label(before)} and {label(after)}"
                ),
                [(label(size), girth) for girth in broken],
                [
                    (label(neighbour), girth)
                    for neighbour in (before, after)
                    for girth in broken
                ],
            )


def missing_widest_label(product: dict, sizes: list[dict]):
    if any(number(size.get("wcirc")) for size in sizes) and not product["sz"].get("wl"):
        yield Lead(
            [],
            "widest circumference is given without saying where it is measured",
            [("", "wl")],
        )


CHECKS = [
    Check(
        "missing_size_code",
        "Missing size code",
        "A size has no size code (sc), so its place in the size order is unknown.",
        missing_size_code,
        for_contributors=False,
    ),
    Check(
        "invalid_values",
        "Invalid values",
        "Measurements that are not positive numbers.",
        invalid_values,
    ),
    Check(
        "duplicate_labels",
        "Duplicate size names",
        "Two sizes share a full size name (sl), so they cannot be told apart by name.",
        duplicate_labels,
    ),
    Check(
        "identical_sizes",
        "Identical sizes",
        "Differently named sizes with the same length and girth, often a copy-paste "
        "slip. Sizes with only a length are not compared.",
        identical_sizes,
    ),
    Check(
        "size_order",
        "Measurement drops as size grows",
        "Length or circumference gets smaller from one size to the next larger one.",
        size_order,
    ),
    Check(
        "narrow_knot",
        "Knot narrower than the shaft",
        "A knot should be wider than the normal circumference. These sizes are the "
        "exceptions.",
        narrow_knot,
        wrong_value=True,
    ),
    Check(
        "implausible_girth",
        "Implausibly large circumference",
        "Circumferences far larger than the length, which suggests a unit or "
        "diameter-to-circumference conversion problem. Where all values are π × a "
        "round number, those numbers may already be the circumferences, or diameters "
        "in cm. Eggs and plugs are excluded.",
        implausible_girth,
    ),
    Check(
        "proportion_outlier",
        "Size out of proportion",
        "One size's girth does not fit the proportions of the sizes on either side, "
        "which usually means a single wrong value.",
        proportion_outlier,
        wrong_value=True,
    ),
    Check(
        "missing_widest_label",
        "Widest point not named",
        "A widest circumference is given without the location it is measured at.",
        missing_widest_label,
        for_contributors=False,
    ),
]


def load_confirmed(path: Path = CONFIRMED) -> list[dict]:
    """Confirmations: {check, product_id, reason, catalog, sizes}, where sizes is
    the product's "sz" entry when it was checked."""
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save_confirmed(entries: list[dict], path: Path = CONFIRMED) -> None:
    path.write_text(
        json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def confirmed_checks(product: dict, confirmed: list[dict]) -> set[str]:
    """Checks confirmed correct for this product. A confirmation lapses once the
    catalog changes the product's sizes, so the finding is checked again."""
    return {
        entry["check"]
        for entry in confirmed
        if entry["product_id"] == product.get("id")
        and entry["sizes"] == product.get("sz")
    }


def audit(catalog: list[dict], confirmed: list[dict] = ()) -> list[Finding]:
    findings = []
    for product in catalog:
        sizes = [
            size
            for size in product.get("sz", {}).get("s") or []
            if isinstance(size, dict)
        ]
        skipped = confirmed_checks(product, confirmed) if confirmed else set()
        for check in CHECKS:
            if check.key in skipped:
                continue
            for lead in check.run(product, sizes):
                findings.append(
                    Finding(
                        check.key,
                        product["id"],
                        str(product.get("vn") or ""),
                        str(product.get("n") or "").strip(),
                        lead.sizes,
                        lead.detail,
                        check.wrong_value,
                        [list(mark) for mark in lead.suspect],
                        [list(mark) for mark in lead.compared],
                    )
                )
    return findings


def contributor_issues(
    catalog: list[dict], confirmed: list[dict] = ()
) -> dict[object, list[dict]]:
    """Findings contributors should see, by product ID."""
    checks = {check.key: check for check in CHECKS}
    issues: dict[object, list[dict]] = {}
    for finding in audit(catalog, confirmed):
        if checks[finding.check].for_contributors:
            issues.setdefault(finding.product_id, []).append(
                {
                    "detail": finding.detail,
                    "sizes": finding.sizes,
                    "wrong_value": finding.wrong_value,
                }
            )
    return issues
