import unittest

import copy

from server.catalog_checks import audit, contributor_issues


def product(product_id, sizes, product_type="Dildo", widest_label="Knot"):
    return {
        "id": product_id,
        "n": f"Product {product_id}",
        "vn": "Vendor",
        "pt": product_type,
        "sz": {"wl": widest_label, "s": sizes},
    }


def size(short, length=None, circ=None, wcirc=None, code=None, name=None):
    entry = {"ShortLabel": short, "sl": name or short, "len": length, "circ": circ}
    if wcirc is not None:
        entry["wcirc"] = wcirc
    if code is not None:
        entry["sc"] = code
    return entry


# Fantasy Toybox's Austin: L circumference should be 6.75, not 9.8.
AUSTIN = product(
    138,
    [
        size("XS", 5.5, 3.9, 5.4, 1),
        size("S", 6.3, 4.5, 6.3, 2),
        size("M", 7.8, 5.3, 7.4, 3),
        size("L", 9.5, 9.8, 9.5, 4),
        size("XL", 11.3, 7.9, 11.3, 5),
    ],
)


def findings(*products):
    return [
        (finding.check, finding.product_id, finding.sizes)
        for finding in audit(list(products))
    ]


class CatalogChecksTest(unittest.TestCase):
    def test_consistent_product_has_no_findings(self):
        self.assertEqual(
            findings(
                product(
                    1,
                    [
                        size("S", 5.5, 3.9, 5.4, 1),
                        size("M", 7.6, 5.3, 7.4, 2),
                        size("L", 9.5, 6.75, 9.5, 3),
                    ],
                )
            ),
            [],
        )

    def test_single_wrong_circumference_is_reported_three_ways(self):
        self.assertEqual(
            findings(AUSTIN),
            [
                ("size_order", 138, ["L", "XL"]),
                ("narrow_knot", 138, ["L"]),
                ("proportion_outlier", 138, ["L"]),
            ],
        )
        # Only checks that pinpoint one wrong value mark sizes to leave out.
        self.assertEqual(
            [finding.wrong_value for finding in audit([AUSTIN])], [False, True, True]
        )

    def test_only_knots_must_be_wider_than_the_shaft(self):
        # Fantasy Toybox's Tyrant Double Knot: the XS knot is narrower than XS.
        tyrant = product(
            1732,
            [
                size("XS", 5.1, 5.4, 4.7, 1),
                size("S", 5.7, 5.7, 6.7, 2),
                size("M", 7.3, 7.3, 8.5, 3),
            ],
        )
        [finding] = [f for f in audit([tyrant]) if f.check == "narrow_knot"]
        self.assertEqual(finding.sizes, ["XS"])
        self.assertEqual(
            finding.detail, "XS has a knot narrower than the normal circumference"
        )
        # Kose's medial ring is narrower than its shaft in most sizes, which a
        # medial ring may be.
        kose = product(
            1061,
            [
                size("S", 5.5, 6, 5.75, 1),
                size("M", 6, 6.8, 6.75, 2),
                size("L", 7, 7, 7.25, 3),
                size("XL", 10, 7.5, 7, 4),
            ],
            widest_label="Medial Ring",
        )
        self.assertNotIn("narrow_knot", [f.check for f in audit([kose])])

    def test_labels_and_copied_sizes(self):
        # Fantasy Toybox's Roc: the smallest size's full name says Medium.
        roc = product(
            1306,
            [
                size("XS", 4.1, 5, code=2, name="Medium"),
                size("S", 5, 6.1, code=3, name="Small"),
                size("M", 5.7, 7.1, code=4, name="Medium"),
            ],
        )
        copied = product(3, [size("S", 6.1, 5, code=1), size("L", 6.1, 5, code=3)])
        length_only = product(4, [size("S", 6.1, code=1), size("L", 6.1, code=3)])
        results = audit([roc, copied, length_only])
        self.assertEqual(
            [(finding.check, finding.product_id, finding.sizes) for finding in results],
            [
                ("duplicate_labels", 1306, ["XS", "M"]),
                ("identical_sizes", 3, ["S", "L"]),
            ],
        )
        self.assertIn("XS and M share the full size name “Medium”", results[0].detail)
        self.assertEqual(results[0].suspect, [["XS", "sl"], ["M", "sl"]])

    def test_lengths_out_of_size_order_skip_length_based_checks(self):
        self.assertEqual(
            findings(
                product(
                    4,
                    [
                        size("S", 19, 5, code=1),
                        size("M", 11, 6, code=2),
                        size("L", 12, 4, code=3),
                    ],
                )
            ),
            [("size_order", 4, ["S", "M"])],
        )

    def test_implausible_circumferences_explain_likely_cause(self):
        flint = product(
            126,
            [
                size("S", 5.3, 21.99, code=1),
                size("M", 6.5, 28.27, code=2),
                size("L", 8.5, 34.56, code=3),
            ],
        )
        centimetres = product(
            171, [size("S", 5.8, 24.76, code=1), size("M", 7.3, 29.47, code=2)]
        )
        egg = product(
            259,
            [size("S", 2, 8, code=1), size("M", 3, 12, code=2)],
            product_type="OviAndEgg",
        )
        results = audit([flint, centimetres, egg])
        self.assertEqual(
            [(finding.check, finding.product_id) for finding in results],
            [("implausible_girth", 126), ("implausible_girth", 171)],
        )
        self.assertIn("π × (7, 9, 11)", results[0].detail)
        self.assertIn("centimetres", results[1].detail)

    def test_invalid_values_and_unnamed_widest_point(self):
        self.assertEqual(
            findings(
                product(5, [size("S", "6in", 5, code=1), size("3XS", 8, 6)]),
                product(6, [size("S", 5, 5, 6, 1)], widest_label=""),
            ),
            [
                ("missing_size_code", 5, ["3XS"]),
                ("invalid_values", 5, ["S"]),
                ("missing_widest_label", 6, []),
            ],
        )

    def test_contributors_see_measurement_and_size_name_issues(self):
        catalog = [
            product(5, [size("S", "6in", 5, code=1), size("3XS", 8, 6)]),
            product(6, [size("S", 5, 5, 6, 1)], widest_label=""),
            product(
                7,
                [
                    size("S", 2, code=1, name="Medium"),
                    size("M", 4, code=2, name="Medium"),
                ],
            ),
        ]
        # Missing size codes and widest-point names only concern catalog upkeep.
        self.assertEqual(
            contributor_issues(catalog),
            {
                5: [
                    {
                        "detail": "S length is '6in'",
                        "sizes": ["S"],
                        "wrong_value": False,
                    }
                ],
                7: [
                    {
                        "detail": "S and M share the full size name “Medium”, so "
                        "they count as one size and cannot get separate outlines",
                        "sizes": ["S", "M"],
                        "wrong_value": False,
                    }
                ],
            },
        )

    def test_confirmed_findings_are_skipped_until_the_sizes_change(self):
        # Fantasy Toybox's Depths of Hell really narrows as it gets longer.
        depths = product(
            1927,
            [
                size("S", 9.8, 5.9, 7, 1),
                size("M", 16.1, 5.5, 7, 2),
                size("L", 22.4, 5.1, 7, 3),
            ],
        )
        confirmed = [
            {
                "check": "size_order",
                "product_id": 1927,
                "reason": "Tapers",
                "catalog": "v244",
                "sizes": copy.deepcopy(depths["sz"]),
            }
        ]
        self.assertEqual(len(audit([depths])), 2)
        self.assertEqual(audit([depths], confirmed), [])
        self.assertEqual(contributor_issues([depths], confirmed), {})
        changed = copy.deepcopy(depths)
        changed["sz"]["s"][2]["circ"] = 4.9
        self.assertEqual(
            [finding.check for finding in audit([changed], confirmed)],
            ["size_order", "size_order"],
        )

    def test_findings_mark_the_values_they_point_at(self):
        results = audit([AUSTIN])
        widest = next(f for f in results if f.check == "narrow_knot")
        self.assertEqual(widest.suspect, [["L", "circ"], ["L", "wcirc"]])
        self.assertIn(["XL", "wcirc"], widest.compared)
        order = next(f for f in results if f.check == "size_order")
        self.assertEqual(order.suspect, [["L", "circ"], ["XL", "circ"]])
        self.assertEqual(order.compared, [["L", "len"], ["XL", "len"]])


if __name__ == "__main__":
    unittest.main()
