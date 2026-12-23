"""PostgreSQL advisory lock key shared by catalogue writers."""

# Keep this key and its offsets stable across upgrades.
ADVISORY_LOCK = 0x61676869  # 'aghi'
