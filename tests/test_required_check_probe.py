"""Temporary PR-only probe. Remove before the green run."""
import sys


def test_required_python_check_blocks_merge():
    assert sys.version_info[:2] != (3, 12), "Intentional red CI probe for early auto-merge"
