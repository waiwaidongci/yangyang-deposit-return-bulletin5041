import unittest

from service.domain import semantics


def package(**changes):
    record = {'barcode': '4006381333931', 'market': 'west-bay', 'material': 'pet', 'capacity_ml': 500,
              'from': '2026-10-01', 'until': '2027-01-01', 'deposit_cents': 15, 'bulletin': 'WB return 031'}
    return dict(semantics.clean_record(record | changes), id='packaging-31', source_revision='morning')


class DepositTests(unittest.TestCase):
    def setUp(self):
        self.query = {'barcode': '4006381333931', 'market': 'west-bay', 'day': '2026-11-18'}

    def test_fullwidth_scanner_input_and_leading_zero_are_preserved(self):
        self.assertEqual(semantics.gtin('４００６ ３８１３３３９３１'), '04006381333931')

    def test_invalid_check_digit_is_not_treated_as_a_neighboring_barcode(self):
        with self.assertRaisesRegex(ValueError, 'barcode_check_digit_mismatch'):
            semantics.gtin('4006381333930')

    def test_foreign_market_is_disclosed_but_cannot_confirm_deposit(self):
        actual, context = semantics.select([package(market='east-hill')], self.query)
        self.assertEqual(actual, [])
        self.assertEqual(context['other_markets'], ['east-hill'])

    def test_expires_exactly_at_bulletin_end(self):
        actual, context = semantics.select([package()], dict(self.query, day='2027-01-01'))
        self.assertEqual(actual, [])
        self.assertEqual(context['excluded']['expired'], 1)

    def test_conflicting_bulletins_are_not_resolved_by_recency_alone(self):
        one = package()
        two = dict(package(deposit_cents=20), id='packaging-32')
        actual, _ = semantics.select([one, two], self.query)
        self.assertEqual(semantics.outcome(actual, self.query), 'conflicting_packaging_bulletins')

    def test_scanner_rejects_a_different_packaging_material(self):
        actual, context = semantics.select([package()], dict(self.query, material='glass'))
        self.assertEqual(actual, [])
        self.assertEqual(context['excluded']['packaging_mismatch'], 1)

    def test_zero_deposit_remains_visible_but_ineligible(self):
        actual, _ = semantics.select([package(deposit_cents=0)], self.query)
        self.assertEqual(semantics.outcome(actual, self.query), 'published_as_nonreturnable')
