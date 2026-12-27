#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for nihilError.py"""

import pytest
import sys

from nihil.exceptions import (
    NihilError,
    DockerUnavailable,
    ImagePullFailed,
    ContainerNotFound,
    ContainerCreateFailed,
    ImageRemoveFailed,
)


class TestNihilError:
    """Tests for the Nihil exceptions"""
    
    def test_nihil_error_basic(self):
        """Base exception without a hint"""
        error = NihilError(message="Test error", exit_code=42)
        
        assert error.message == "Test error"
        assert error.exit_code == 42
        assert error.hint is None
        assert str(error) == "Test error"
    
    def test_nihil_error_with_hint(self):
        """Exception with a hint"""
        error = NihilError(message="Test error", exit_code=42, hint="Try this")
        
        assert error.hint == "Try this"
        assert str(error) == "Test error\nHint: Try this"
    
    def test_docker_unavailable_exit_code(self):
        """DockerUnavailable has the right exit code"""
        error = DockerUnavailable("Docker not running")
        
        assert error.exit_code == 2
        assert "Docker" in error.message
        assert error.hint is not None
    
    def test_docker_unavailable_custom_hint(self):
        """DockerUnavailable with a custom hint"""
        error = DockerUnavailable("Docker not running", hint="Custom hint")
        
        assert error.hint == "Custom hint"
    
    def test_image_pull_failed_exit_code(self):
        """ImagePullFailed has the right exit code"""
        error = ImagePullFailed(image="test-image", message="Pull failed")
        
        assert error.exit_code == 3
        assert error.image == "test-image"
        assert "Pull failed" in error.message
    
    def test_container_not_found_exit_code(self):
        """ContainerNotFound has the right exit code"""
        error = ContainerNotFound(name="my-container")
        
        assert error.exit_code == 4
        assert error.name == "my-container"
        assert "my-container" in error.message
    
    def test_container_create_failed_exit_code(self):
        """ContainerCreateFailed has the right exit code"""
        error = ContainerCreateFailed(name="my-container", message="Create failed")
        
        assert error.exit_code == 6
        assert error.name == "my-container"
    
    def test_image_remove_failed_exit_code(self):
        """ImageRemoveFailed has the right exit code"""
        error = ImageRemoveFailed(image="test-image", message="Remove failed")
        
        assert error.exit_code == 10
        assert error.image == "test-image"
