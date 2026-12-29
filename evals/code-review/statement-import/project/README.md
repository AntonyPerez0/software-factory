# ledger

Imports bank statement exports. Every amount in an export has two decimals and may have thousands separators. Money that leaves the account is negative. The importer keeps amounts as whole cents.

Run the tests with `python3 -m unittest tests.test_amounts`.
