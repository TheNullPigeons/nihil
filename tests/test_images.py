#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests pour nihil.features.images (registre et short_image_name)."""

import pytest

from nihil.features.images import (
    DEFAULT_IMAGE,
    AVAILABLE_IMAGES,
    short_image_name,
)


class TestImagesRegistry:
    """Constantes du registre d'images."""

    def test_default_image(self):
        assert DEFAULT_IMAGE == "ghcr.io/thenullpigeons/full:latest"

    def test_available_images_has_full_ad_web_ctf(self):
        assert "full" in AVAILABLE_IMAGES
        assert "ad" in AVAILABLE_IMAGES
        assert "web" in AVAILABLE_IMAGES
        assert "defender" in AVAILABLE_IMAGES

    def test_full_and_default_match(self):
        assert AVAILABLE_IMAGES["full"] == DEFAULT_IMAGE


class TestShortImageName:
    """Nom court pour l'affichage."""

    def test_known_full_returns_full(self):
        assert short_image_name("ghcr.io/thenullpigeons/full:latest") == "full:main"

    def test_known_full_flock_returns_full(self):
        assert short_image_name("ghcr.io/thenullpigeons/full:flock") == "full"

    def test_known_ad_returns_ad(self):
        assert short_image_name("ghcr.io/thenullpigeons/ad:latest") == "ad:main"

    def test_known_ad_nest_returns_ad(self):
        assert short_image_name("ghcr.io/thenullpigeons/ad:nest") == "ad"

    def test_known_web_returns_web(self):
        assert short_image_name("ghcr.io/thenullpigeons/web:latest") == "web:main"

    def test_known_web_beak_returns_web(self):
        assert short_image_name("ghcr.io/thenullpigeons/web:beak") == "web"

    def test_known_defender_returns_defender(self):
        assert short_image_name("ghcr.io/thenullpigeons/defender:latest") == "defender:main"

    def test_known_defender_coo_returns_defender(self):
        assert short_image_name("ghcr.io/thenullpigeons/defender:coo") == "defender"

    def test_unknown_with_slash_uses_last_part(self):
        assert short_image_name("registry/foo/bar:v1") == "bar:v1"

    def test_unknown_no_slash_unchanged(self):
        assert short_image_name("localonly") == "localonly"


@pytest.mark.parametrize("reference,tags,expected", [
    ("ghcr.io/thenullpigeons/full:latest", [], "main"),
    (None, ["nihil/full:dev", "ghcr.io/thenullpigeons/full:latest"], "main"),
    (None, ["ghcr.io/thenullpigeons/full:dev", "ghcr.io/thenullpigeons/full:latest"], "main"),
    ("ghcr.io/thenullpigeons/full:dev", ["ghcr.io/thenullpigeons/full:latest"], "dev"),
    (None, ["ghcr.io/thenullpigeons/full:dev"], "dev"),
    (None, ["nihil/full:dev"], "dev"),
    (None, ["ghcr.io/alice/full:latest"], "dev"),
])
def test_promoted_image_display_uses_main_without_changing_build_version(reference, tags, expected):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from nihil.manager import NihilManager

    image = SimpleNamespace(
        tags=tags, short_id="sha256:abc123def456",
        attrs={"Config": {"Labels": {"org.nihil.version": "dev"}}},
    )
    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.client.images.get.return_value = image
    manager.AVAILABLE_IMAGES = {"full": "ghcr.io/thenullpigeons/full:dev"}
    target = reference or image
    assert manager.get_image_display_version(target) == f"{expected} @abc123def456"
    assert manager.get_image_version(target) == "dev"


def test_inventory_and_container_status_do_not_depend_on_active_source():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import docker
    from nihil.manager import NihilManager
    from nihil.features.images import AVAILABLE_IMAGES

    def image(reference, image_id, labels=None):
        return SimpleNamespace(tags=[reference], id=image_id,
                               attrs={"Config": {"Labels": labels or {}}})

    upstream = image("ghcr.io/thenullpigeons/full:latest", "upstream")
    personal = image("ghcr.io/alice/full:nihil-full-custom", "personal")
    snapshot = image("nihil/full:nihil_full-custom", "old")
    unrelated = image("redis:latest", "redis")
    manager = NihilManager.__new__(NihilManager)
    manager.personal_image_repo = "alice/nihil-images"
    manager.client = Mock()
    manager.client.images.list.return_value = [upstream, personal, snapshot, unrelated]
    refs = {i.tags[0]: i for i in (upstream, personal, snapshot)}
    def lookup(reference):
        if reference not in refs:
            raise docker.errors.ImageNotFound(reference)
        return refs[reference]
    manager.client.images.get.side_effect = lookup
    current = SimpleNamespace(image=personal, attrs={"Config": {"Image": personal.tags[0]}})
    old = SimpleNamespace(image=snapshot, attrs={"Config": {"Image": personal.tags[0]}})
    missing = SimpleNamespace(image=snapshot, attrs={"Config": {"Image": "ghcr.io/alice/web:missing"}})
    pinned_id = SimpleNamespace(image=personal, attrs={"Config": {"Image": "sha256:personal"}})
    manager.client.containers.list.return_value = [current, old, missing]

    for registry in (AVAILABLE_IMAGES, {"full": personal.tags[0]}):
        manager.AVAILABLE_IMAGES = registry
        assert manager.list_images() == [upstream, personal, snapshot]
        assert manager.list_containers() == [current, old, missing]
        assert manager.get_image_source(upstream) == "upstream"
        assert manager.get_image_source(personal) == "personal"
        assert manager.get_image_source(snapshot) == "local"
        assert manager.get_container_source(old) == "personal"
        assert manager.is_container_image_current(current) is True
        assert manager.is_container_image_current(old) is False
        assert manager.is_container_image_current(missing) is None
        assert manager.is_container_image_current(pinned_id) is None


def test_labeled_images_from_other_forks_are_included():
    from types import SimpleNamespace
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    labels = {"org.nihil.app": "Nihil"}
    img = SimpleNamespace(tags=["ghcr.io/previous-owner/full:custom", "nihil/full:backup"],
                          attrs={"Config": {"Labels": labels}})
    assert manager.get_image_source(img) == "personal"
    img.tags = []
    assert manager.get_image_source(img) == "local"
    assert manager.image_source("ghcr.io/stranger/redis:latest") == "Unknown"


def test_image_usage_tracks_exact_ids_and_includes_stopped_containers():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.client.containers.list.return_value = [
        SimpleNamespace(name="running-lab", status="running", attrs={
            "Image": "sha256:old", "Config": {"Image": "full:latest"}}),
        SimpleNamespace(name="stopped-lab", status="exited", attrs={
            "Image": "sha256:old", "Config": {"Image": "full:latest"}}),
        SimpleNamespace(name="new-lab", status="exited", attrs={
            "Image": "sha256:new", "Config": {"Image": "full:latest"}}),
    ]
    assert manager.get_image_usage() == {
        "sha256:old": ["running-lab", "stopped-lab"], "sha256:new": ["new-lab"]}
    manager.client.containers.list.assert_called_once_with(all=True)


def test_image_usage_does_not_report_unused_when_inventory_fails():
    from unittest.mock import Mock
    import docker
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.client.containers.list.side_effect = docker.errors.APIError("unavailable")
    assert manager.get_image_usage() is None
    manager.client.containers.list.side_effect = None
    manager.client.containers.list.return_value = []
    assert manager.get_image_usage() == {}


def test_unused_image_removes_tag_and_digest_without_force():
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    import docker
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.get_image_usage = Mock(return_value={})
    image_id = "sha256:old"
    tag = "nihil/full:main"
    digest = "ghcr.io/thenullpigeons/full@sha256:digest"
    img = SimpleNamespace(id=image_id, attrs={"RepoTags": [tag], "RepoDigests": [digest]})
    conflict = docker.errors.APIError("multiple repositories", response=SimpleNamespace(status_code=409))
    manager.client.images.remove.side_effect = [conflict, None, None]
    manager.client.images.get.side_effect = [img, img, img, docker.errors.ImageNotFound("gone")]
    manager.remove_unused_image(image_id)
    assert manager.client.images.remove.call_args_list == [
        call(image_id, force=False, noprune=True),
        call(tag, force=False, noprune=True),
        call(digest, force=False, noprune=True),
    ]


def test_unused_image_stops_if_container_appears_during_reference_removal():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import docker
    import pytest
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.get_image_usage = Mock(side_effect=[{}, {"sha256:old": ["lab"]}])
    manager.client.images.remove.side_effect = docker.errors.APIError(
        "conflict", response=SimpleNamespace(status_code=409))
    manager.client.images.get.return_value = SimpleNamespace(attrs={
        "RepoTags": ["nihil/full:main"], "RepoDigests": ["ghcr.io/alice/full@sha256:x"]})
    with pytest.raises(RuntimeError, match="used by lab"):
        manager.remove_unused_image("sha256:old")
    manager.client.images.remove.assert_called_once_with("sha256:old", force=False, noprune=True)


def test_remove_image_takes_a_snapshot_that_docker_refuses_by_id():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import docker
    import pytest
    from nihil.exceptions import ImageRemoveFailed
    from nihil.manager import NihilManager

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    tag, digest = "nihil/full:dev-old", "ghcr.io/thenullpigeons/full@sha256:digest"
    img = SimpleNamespace(id="sha256:old", attrs={"RepoTags": [tag], "RepoDigests": [digest]})
    conflict = docker.errors.APIError("multiple repositories", response=SimpleNamespace(status_code=409))
    manager.get_image_usage = Mock(return_value={})
    manager.client.images.remove.side_effect = [conflict, None, None]
    manager.client.images.get.side_effect = [img, img, img, img, docker.errors.ImageNotFound("gone")]
    assert manager.remove_image(tag) is True
    assert [c.args[0] for c in manager.client.images.remove.call_args_list] == ["sha256:old", tag, digest]

    manager.client.images.get.side_effect = [img]
    manager.client.images.remove.reset_mock()
    manager.get_image_usage.return_value = {"sha256:old": ["lab"]}
    with pytest.raises(ImageRemoveFailed, match="used by lab"):
        manager.remove_image(tag)
    manager.client.images.remove.assert_not_called()


def test_remove_image_raises_on_unexpected_docker_error():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import docker
    import pytest
    from nihil.manager import NihilManager
    from nihil.exceptions import ImageRemoveFailed

    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.client.images.get.return_value = SimpleNamespace(id="sha256:deadbeef")
    manager.get_image_usage = Mock(return_value={})
    response = SimpleNamespace(status_code=500, url="http+docker://localhost/images", reason="Server Error")
    # A 500 (not 409/404) must surface as an error instead of returning None.
    manager.client.images.remove.side_effect = docker.errors.APIError("server error", response=response)
    with pytest.raises(ImageRemoveFailed):
        manager.remove_image("nihil/full:local")


class TestVariantConsistency:
    """A single source of truth (VARIANTS) must stay in sync with everything derived from it."""

    def test_available_images_and_descriptions_cover_every_variant(self):
        from nihil.features.images import VARIANTS, AVAILABLE_IMAGES, VARIANT_DESCRIPTIONS
        assert set(AVAILABLE_IMAGES) == set(VARIANTS)
        assert set(VARIANT_DESCRIPTIONS) == set(VARIANTS)

    def test_parser_choices_include_every_variant(self):
        from nihil.features.images import VARIANTS
        from nihil.cli.parser import create_parser
        parser = create_parser()
        found = set()
        for action in parser._subparsers._group_actions[0].choices.values():
            for sub in action._actions:
                if sub.choices:
                    found.update(c for c in sub.choices if c in VARIANTS)
        assert set(VARIANTS) <= found

    def test_trigger_build_accepts_every_variant(self):
        from types import SimpleNamespace
        from nihil.features.images import VARIANTS
        from nihil.features.image_sources import ImageSourceManager, ImageSourceError
        config = SimpleNamespace(image_sources_home=__import__("pathlib").Path("/tmp"),
                                 image_sources_upstream_path=__import__("pathlib").Path("/tmp"),
                                 image_source_active="nowhere")
        manager = ImageSourceManager(config)
        # Unknown source raises AFTER the variant check, so a known variant gets past validation.
        for variant in (*VARIANTS, "all"):
            with __import__("pytest").raises(ImageSourceError, match="Unknown source"):
                manager.trigger_build(variant=variant)
