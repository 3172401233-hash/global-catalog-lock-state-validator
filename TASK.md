# Task Scope

The task models global catalog lock ownership across database and relation
levels. It must distinguish valid locks from stale transaction-cache state,
detect cross-database wait cycles, and produce a safe recovery order.

All inputs are offline events. The implementation must not connect to a
database. Tests use the Python standard library and run with
`python -m unittest`.
