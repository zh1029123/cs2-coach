"""Smoke test for the installed package and test environment."""

from importlib import import_module


def test_package_can_be_imported():
    import_module("cs2_coach")
