# Domain exceptions (Docker, images, containers)
from nihil.exceptions.errors import (
    NihilError,
    DockerUnavailable,
    ImageNotFound,
    ImagePullFailed,
    ContainerNotFound,
    ContainerNotRunning,
    ContainerCreateFailed,
    ContainerStartFailed,
    ContainerStopFailed,
    ContainerRemoveFailed,
    ImageRemoveFailed,
)

__all__ = [
    "NihilError",
    "DockerUnavailable",
    "ImageNotFound",
    "ImagePullFailed",
    "ContainerNotFound",
    "ContainerNotRunning",
    "ContainerCreateFailed",
    "ContainerStartFailed",
    "ContainerStopFailed",
    "ContainerRemoveFailed",
    "ImageRemoveFailed",
]
