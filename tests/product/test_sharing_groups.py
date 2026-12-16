from __future__ import annotations

import os
from pathlib import Path

import pytest

from pallas.product.sharing_groups import (
    SharingGroup,
    SharingGroupConflictError,
    SharingGroupNotFoundError,
    SharingGroupStoreError,
    clear_sharing_groups_cache,
    create_sharing_group,
    delete_sharing_group,
    get_sharing_group,
    list_sharing_groups,
    resolve_shared_group_ids,
    update_sharing_group,
)


@pytest.fixture(autouse=True)
def _sharing_groups_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    yield
    clear_sharing_groups_cache()


def test_sharing_group_create_update_delete_with_revision() -> None:
    created = create_sharing_group(
        name="实习群",
        note="相互接话",
        member_group_ids=[200, 100],
        capabilities={"corpus": True},
    )
    assert created.revision == 1
    assert created.member_group_ids == [100, 200]
    assert created.capabilities == {"corpus": True, "jargon": False, "memory": False}

    listed = list_sharing_groups()
    assert [item.group_id for item in listed] == [created.group_id]
    assert get_sharing_group(created.group_id) == created

    updated = update_sharing_group(
        created.group_id,
        revision=1,
        name="正式群",
        member_group_ids=[100, 300],
        capabilities={"corpus": False},
    )
    assert updated.revision == 2
    assert updated.name == "正式群"
    assert updated.member_group_ids == [100, 300]
    assert updated.capabilities == {"corpus": False, "jargon": False, "memory": False}

    with pytest.raises(SharingGroupConflictError):
        update_sharing_group(created.group_id, revision=1, name="旧版本")
    with pytest.raises(SharingGroupNotFoundError):
        update_sharing_group("missing", revision=1, name="不存在")

    delete_sharing_group(created.group_id, revision=2)
    assert list_sharing_groups() == []
    with pytest.raises(SharingGroupNotFoundError):
        delete_sharing_group(created.group_id, revision=2)


def test_sharing_group_validation() -> None:
    with pytest.raises(ValueError, match="互通组名称不能为空"):
        create_sharing_group(name="   ")
    with pytest.raises(ValueError, match="成员群号不能重复"):
        create_sharing_group(name="重复群", member_group_ids=[1, 1])
    with pytest.raises(ValueError, match="群号必须为正整数"):
        create_sharing_group(name="非法群号", member_group_ids=[0])
    with pytest.raises(ValueError, match="未知的共享能力"):
        create_sharing_group(name="未知能力", capabilities={"unknown": True})
    with pytest.raises(ValueError, match="String should match pattern"):
        create_sharing_group(name="非法颜色", color="red")


def test_resolve_shared_groups_is_direct_and_non_transitive() -> None:
    shared_ab = create_sharing_group(name="AB", member_group_ids=[100, 200], capabilities={"corpus": True})
    shared_bc = create_sharing_group(name="BC", member_group_ids=[200, 300], capabilities={"corpus": True})
    disabled = create_sharing_group(
        name="禁用组", member_group_ids=[100, 400], capabilities={"corpus": True}, enabled=False
    )
    no_corpus = create_sharing_group(name="无接话", member_group_ids=[100, 500], capabilities={"corpus": False})
    assert shared_ab.enabled
    assert shared_bc.enabled
    assert not disabled.enabled
    assert not no_corpus.capabilities["corpus"]

    assert resolve_shared_group_ids(100, "corpus") == {100, 200}
    assert resolve_shared_group_ids(200, "corpus") == {100, 200, 300}
    assert resolve_shared_group_ids(999, "corpus") == {999}
    assert resolve_shared_group_ids(100) == {100, 200}
    assert resolve_shared_group_ids(100, "unknown") == {100}


def test_resolve_falls_back_to_self_on_corrupt_store() -> None:
    Path(os.environ["PALLAS_SHARING_GROUPS_PATH"]).write_text("{not-json", encoding="utf-8")
    clear_sharing_groups_cache()

    assert resolve_shared_group_ids(100, "corpus") == {100}
    with pytest.raises(SharingGroupStoreError):
        list_sharing_groups()


def test_sharing_group_model_requires_hex_color() -> None:
    group = SharingGroup(name="合法", color="#AABBCC", capabilities={"corpus": True})
    assert group.color == "#AABBCC"
    assert group.capabilities == {"corpus": True, "jargon": False, "memory": False}
