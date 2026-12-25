"""Characterize both OCI readers with synthetic layers, not a native runtime."""

import tarfile
from pathlib import Path

import pytest

from pycontainer import layer_inspect, stages
from pycontainer.builder import ImageBuilder
from pycontainer.config import CopyFromConfig, StageConfig
from pycontainer.layer_inspect import LayerInspectionError, merge_layers, read_merged_file
from pycontainer.stages import StageCopy, StageError, StageImage, StageView, read_entries
from test_layer_inspect import tar
from test_stage_build import config, install_images
from test_stages import content, copy, make_image, summary


def inspect_sources(image: StageImage) -> list[tuple[Path, str]]:
    return [(Path(layer.tar_path), layer.media_type) for layer in image.layers]


def read_stage(
    image: StageImage, *specs: CopyFromConfig, views: list[StageView] | None = None
) -> StageCopy:
    return read_entries(
        image, list(enumerate(specs)), view_observer=views.append if views is not None else None
    )


def test_characterizes_ordinary_and_opaque_whiteouts(tmp_path):
    image = make_image(
        tmp_path,
        tar(("app/gone", b"old"), ("app/replaced", b"old"), ("app/sub/lower", b"old")),
        tar(
            ("app/replaced", b"new"), ("app/.wh.replaced", b""), ("app/.wh.gone", b""),
            ("app/sub/upper", b"upper"), ("app/sub/.wh..wh..opq", b""),
        ),
    )
    views: list[StageView] = []
    with read_stage(image, copy("/app/", "/out/"), views=views) as result:
        assert [item.path for item in views[0].list("/app/sub")] == ["/app/sub/upper"]
        assert views[0].stat("/app/gone") is None
        entries = summary(result)
        assert sorted(entries) == ["/out/replaced", "/out/sub", "/out/sub/upper"]
        assert content(entries["/out/replaced"]) == b"new"

    sources = inspect_sources(image)
    filesystem = merge_layers(sources)
    assert {path for path, _ in filesystem.walk()} == {
        "app", "app/replaced", "app/sub", "app/sub/upper"
    }
    assert read_merged_file(sources, filesystem, "/app/replaced", 3) == b"new"
    assert read_merged_file(sources, filesystem, "/app/sub/upper", 5) == b"upper"


@pytest.mark.parametrize(
    "member, data, expected, inspect_error",
    [
        ("new", b"new", ["/real/gone", "/real/keep", "/real/new"], r"'alias/new' beneath symlink 'alias'"),
        (".wh.gone", b"", ["/real/keep"], r"whiteout beneath symlink 'alias'"),
        (".wh..wh..opq", b"", [], r"whiteout beneath symlink 'alias'"),
    ],
    ids=["member", "ordinary-whiteout", "opaque-whiteout"],
)
def test_characterizes_members_and_whiteouts_beneath_symlink_parents(
    tmp_path, member, data, expected, inspect_error
):
    # See docs/filesystem-parity.md#symlink-parents-during-merge for the merge difference.
    image = make_image(
        tmp_path,
        tar(("real/gone", b"gone"), ("real/keep", b"keep"),
            ("alias", {"type": tarfile.SYMTYPE, "linkname": "real"})),
        tar((f"alias/{member}", data)),
    )

    views: list[StageView] = []
    with read_stage(image, copy("/real/", "/out/"), views=views) as result:
        assert [item.path for item in views[0].list("/real")] == expected
        assert views[0].stat(f"/alias/{member}") is None
        assert [entry.source for entry in result.entries] == (expected or ["/real"])

    with pytest.raises(LayerInspectionError, match=inspect_error):
        merge_layers(inspect_sources(image))


@pytest.mark.parametrize("remove_target", [False, True], ids=["overwritten", "removed"])
def test_characterizes_hardlink_bytes_and_copy_selection(tmp_path, remove_target):
    # Different selection requirements: docs/filesystem-parity.md#hardlinks
    image = make_image(
        tmp_path,
        tar(("app/source", b"old"),
            ("app/link", {"type": tarfile.LNKTYPE, "linkname": "app/source"})),
        tar(("app/.wh.source", b"") if remove_target else ("app/source", b"new")),
    )

    views: list[StageView] = []
    with pytest.raises(StageError, match=r"hardlink to /app/source, outside the copied source"):
        read_stage(image, copy("/app/link", "/out/"), views=views)
    link = views[0].stat("/app/link")
    assert link is not None and link.kind == "hardlink"
    if remove_target:
        with pytest.raises(StageError, match=r"hardlink to /app/source, outside the copied source"):
            read_stage(image, copy("/app/", "/out/"))
    else:
        with read_stage(image, copy("/app/", "/out/")) as result:
            entries = summary(result)
            assert entries["/out/link"].kind == "file"
            assert content(entries["/out/link"]) == b"old"
            assert content(entries["/out/source"]) == b"new"

    sources = inspect_sources(image)
    assert read_merged_file(sources, merge_layers(sources), "/app/link", 3) == b"old"


def test_characterizes_when_a_dangling_hardlink_fails(tmp_path):
    # See docs/filesystem-parity.md#hardlinks for the difference in failure timing.
    image = make_image(tmp_path, tar(
        ("ok", b"ok"), ("broken", {"type": tarfile.LNKTYPE, "linkname": "not-present"}),
    ))

    views: list[StageView] = []
    with read_stage(image, copy("/ok", "/out/"), views=views) as result:
        broken = views[0].stat("/broken")
        assert broken is not None and broken.link == "not-present"
        assert content(result.entries[0]) == b"ok"
    with pytest.raises(StageError, match=r"copy_from\[0\] /broken.*not a regular file"):
        read_stage(image, copy("/broken", "/out/"))

    with pytest.raises(LayerInspectionError, match=r"hardlink 'broken' targets missing path 'not-present'"):
        merge_layers(inspect_sources(image))


def test_characterizes_absolute_and_relative_symlinks_and_dotdot_after_expansion(tmp_path):
    image = make_image(tmp_path, tar(
        ("app/value", b"lexical"), ("app/deep/value", b"resolved"), ("app/deep/nested", None),
        ("app/hop", {"type": tarfile.SYMTYPE, "linkname": "deep/nested"}),
        ("app/relative", {"type": tarfile.SYMTYPE, "linkname": "hop/../value"}),
        ("app/absolute", {"type": tarfile.SYMTYPE, "linkname": "/app/hop/../value"}),
    ))

    views: list[StageView] = []
    with read_stage(image, copy("/app/", "/out/"), views=views) as result:
        relative = views[0].stat("/app/relative")
        absolute = views[0].stat("/app/absolute")
        assert relative is not None and relative.link == "hop/../value"
        assert absolute is not None and absolute.link == "/app/hop/../value"
        entries = summary(result)
        assert entries["/out/relative"].link_target == "deep/value"
        assert entries["/out/absolute"].link_target == "deep/value"
        assert content(entries["/out/deep/value"]) == b"resolved"

    sources = inspect_sources(image)
    filesystem = merge_layers(sources)
    for path in ("/app/relative", "/app/absolute", "/app/hop/../value"):
        assert read_merged_file(sources, filesystem, path, 8) == b"resolved"


def test_characterizes_dotdot_at_root_during_link_expansion(tmp_path):
    # See docs/filesystem-parity.md#symlink-lookup-and-dot-dot for the root traversal difference.
    image = make_image(tmp_path, tar(
        ("app/value", b"value"), ("app/link", {"type": tarfile.SYMTYPE, "linkname": "/../app/value"}),
    ))

    with read_stage(image, copy("/app/", "/out/")) as result:
        assert summary(result)["/out/link"].link_target == "value"

    sources = inspect_sources(image)
    with pytest.raises(LayerInspectionError, match=r"Symlink 'app/link' escapes the image root"):
        read_merged_file(sources, merge_layers(sources), "/app/link", 5)


def test_characterizes_selection_and_content_limits(tmp_path, monkeypatch):
    # Different selection and budgets: docs/filesystem-parity.md#selection-limits-and-errors
    monkeypatch.setattr(stages, "MAX_STAGE_COPY_BYTES", 3)
    image = make_image(tmp_path, tar(("app/a.txt", b"aaa"), ("app/b.txt", b"bbb")))

    with read_stage(image, copy("/app/a*.txt", "/out/")) as result:
        assert [entry.destination for entry in result.entries] == ["/out/a.txt"]
        assert content(result.entries[0]) == b"aaa"
    with pytest.raises(StageError, match="matched nothing"):
        read_stage(image, copy("/app/*.csv", "/out/"))
    with pytest.raises(StageError, match="copied content exceeds 3 bytes"):
        read_stage(image, copy("/app/*.txt", "/out/"))

    sources = inspect_sources(image)
    filesystem = merge_layers(sources)
    assert read_merged_file(sources, filesystem, "/app/a.txt", 3) == b"aaa"
    assert read_merged_file(sources, filesystem, "/app/b.txt", 3) == b"bbb"
    with pytest.raises(LayerInspectionError, match=r"'/app/\*\.txt' is missing"):
        read_merged_file(sources, filesystem, "/app/*.txt", 3)
    with pytest.raises(LayerInspectionError, match="exceeding max_bytes=2"):
        read_merged_file(sources, filesystem, "/app/a.txt", 2)


def test_characterizes_member_limits_before_copy_or_read(tmp_path, monkeypatch):
    monkeypatch.setattr(stages, "MAX_STAGE_MEMBERS", 1)
    monkeypatch.setattr(layer_inspect, "MAX_IMAGE_MEMBERS", 1)
    image = make_image(tmp_path, tar(("first", b"a")), tar(("second", b"b")))

    views: list[StageView] = []
    with pytest.raises(StageError, match="more than 1 tar members"):
        read_stage(image, copy("/first", "/out/"), views=views)
    assert views == []

    with pytest.raises(LayerInspectionError, match="more than 1 layer entries"):
        merge_layers(inspect_sources(image))


def test_characterizes_symlink_parent_in_stage_diagnostics(tmp_path, monkeypatch):
    # The same redirected member is browsable and copyable:
    # docs/filesystem-parity.md#symlink-parents-during-merge
    image = make_image(
        tmp_path,
        tar(("real", None), ("alias", {"type": tarfile.SYMTYPE, "linkname": "real"})),
        tar(("alias/new", b"copied")),
    )
    install_images(monkeypatch, tmp_path, lambda *_args, **_kwargs: image)
    builder = ImageBuilder(
        config(tmp_path, stages=[StageConfig(image.name, image.reference)],
               copy_from=[copy("/alias/new", "/out/")]),
        stage_diagnostics_mode="always",
    )

    builder.build()

    diagnostics = builder.stage_diagnostics
    assert diagnostics is not None
    view: StageView = diagnostics.stage_views()[("linux/amd64", image.name)]
    assert [entry.path for entry in view.list("/real")] == ["/real/new"]
    assert view.stat("/alias/new") is None
    assert diagnostics.to_dict()["stages"][0]["copyFrom"][0]["status"] == "copied"
    with tarfile.open(builder.layers[-2].tar_path, "r:*") as archive:
        stream = archive.extractfile("out/new")
        assert stream is not None
        with stream:
            assert stream.read() == b"copied"
