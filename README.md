# global-catalog-lock-state-validator

Analyze global database catalog lock ownership, cross-database waits, cache
invalidation, and recovery ordering using offline state snapshots.

The implementation targets Python 3.8.2, uses only the standard library, and
does not connect to a database or execute DDL.
