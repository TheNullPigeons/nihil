#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for platform_info.py"""

from unittest.mock import patch

from nihil.utils.platform_info import get_image_platform


def test_get_image_platform_native_amd64():
    """Does not force the platform on a native amd64 host."""
    with patch("nihil.utils.platform_info.platform.machine", return_value="x86_64"):
        assert get_image_platform() is None


def test_get_image_platform_arm64():
    """Forces linux/amd64 on an ARM64 host for the Nihil images."""
    with patch("nihil.utils.platform_info.platform.machine", return_value="arm64"):
        assert get_image_platform() == "linux/amd64"


def test_get_image_platform_unknown_architecture():
    """Lets Docker choose on an unsupported architecture."""
    with patch("nihil.utils.platform_info.platform.machine", return_value="riscv64"):
        assert get_image_platform() is None
