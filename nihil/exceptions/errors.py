#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nihil exceptions (domain errors and exit codes)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class NihilError(Exception):
    """Base class for all Nihil domain errors."""

    message: str
    exit_code: int = 1
    hint: Optional[str] = None

    def __str__(self) -> str:  # pragma: no cover
        if self.hint:
            return f"{self.message}\nHint: {self.hint}"
        return self.message


class DockerUnavailable(NihilError):
    """Raised when Nihil can't talk to the Docker daemon."""

    def __init__(self, message: str, hint: Optional[str] = None):
        super().__init__(
            message=message,
            exit_code=2,
            hint=hint
            or "Check that Docker is running and that your user can access the Docker socket.",
        )


class ImageNotFound(NihilError):
    """Raised when an image is missing locally and cannot be pulled."""

    def __init__(self, image: str, message: Optional[str] = None, hint: Optional[str] = None):
        super().__init__(
            message=message or f"Image not found: '{image}'",
            exit_code=3,
            hint=hint or "Try `nihil info` or check your connection to the registry.",
        )
        self.image = image


class ImagePullFailed(NihilError):
    """Raised when pulling an image fails."""

    def __init__(self, image: str, message: Optional[str] = None, hint: Optional[str] = None):
        super().__init__(
            message=message or f"Impossible de pull l'image: '{image}'",
            exit_code=3,
            hint=hint or "Check the access to the registry (auth, network) and the image name.",
        )
        self.image = image


class ContainerNotFound(NihilError):
    """Raised when a container does not exist."""

    def __init__(self, name: str, message: Optional[str] = None):
        super().__init__(message=message or f"Container not found: '{name}'", exit_code=4)
        self.name = name


class ContainerNotRunning(NihilError):
    """Raised when a container exists but is not running."""

    def __init__(self, name: str, message: Optional[str] = None):
        super().__init__(message=message or f"Container '{name}' is not running.", exit_code=5)
        self.name = name


class ContainerCreateFailed(NihilError):
    """Raised when container creation fails."""

    def __init__(self, name: str, message: Optional[str] = None, hint: Optional[str] = None):
        super().__init__(
            message=message or f"Failed to create container: '{name}'",
            exit_code=6,
            hint=hint,
        )
        self.name = name


class ContainerStartFailed(NihilError):
    """Raised when container start fails."""

    def __init__(self, name: str, message: Optional[str] = None):
        super().__init__(message=message or f"Failed to start container: '{name}'", exit_code=7)
        self.name = name


class ContainerStopFailed(NihilError):
    """Raised when container stop fails."""

    def __init__(self, name: str, message: Optional[str] = None):
        super().__init__(message=message or f"Failed to stop container: '{name}'", exit_code=8)
        self.name = name


class ContainerRemoveFailed(NihilError):
    """Raised when container removal fails."""

    def __init__(self, name: str, message: Optional[str] = None):
        super().__init__(message=message or f"Failed to remove container: '{name}'", exit_code=9)
        self.name = name


class ImageRemoveFailed(NihilError):
    """Raised when removing an image fails."""

    def __init__(self, image: str, message: Optional[str] = None):
        super().__init__(message=message or f"Failed to remove image: '{image}'", exit_code=10)
        self.image = image
