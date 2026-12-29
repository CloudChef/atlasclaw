# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.atlasclaw.agent.runner_tool.runner_execution_flow_stream import (
    collect_object_action_reference_update_from_tool_results,
    collect_object_action_references_from_tool_results,
    collect_workspace_download_references_from_tool_results,
)
from app.atlasclaw.core.security_guard import ensure_user_work_dir
from app.atlasclaw.core.workspace_downloads import (
    WorkspaceDownloadError,
    collect_workspace_download_references_from_payloads,
    resolve_workspace_download_file,
    workspace_download_reference_for_path,
    workspace_download_root,
)


def _user_area(tmp_path: Path, user_id: str, area: str) -> Path:
    root = tmp_path / "users" / user_id / area
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.mark.parametrize(
    ("user_id", "directory"),
    [
        ("alice@example.com", "alice%40example.com"),
        ("auth0|123", "auth0%7C123"),
        ("oidc:sub", "oidc%3Asub"),
        ("\u5f20\u4e09", "%E5%BC%A0%E4%B8%89"),
    ],
)
def test_artifacts_use_runtime_user_directory(tmp_path: Path, user_id: str, directory: str) -> None:
    root = ensure_user_work_dir(tmp_path, user_id)
    artifact = root / "artifact.bin"
    artifact.write_bytes(b"artifact")

    assert workspace_download_root(tmp_path, user_id) == root
    assert root == tmp_path / "users" / directory / "work_dir"
    for candidate in (str(artifact), artifact.name):
        assert collect_workspace_download_references_from_payloads(
            [{"artifact_path": candidate}], workspace_path=tmp_path, user_id=user_id
        ) == [{"path": artifact.name}]


def test_artifacts_keep_percent_encoded_identities_isolated(tmp_path: Path) -> None:
    identities = ["alice@example.com", "alice%40example.com"]
    roots = [ensure_user_work_dir(tmp_path, identity) for identity in identities]
    assert roots == [
        tmp_path / "users" / directory / "work_dir"
        for directory in ("alice%40example.com", "alice%2540example.com")
    ]
    for index, root in enumerate(roots):
        (root / f"private-{index}.txt").write_bytes(identities[index].encode())

    for index, identity in enumerate(identities):
        assert workspace_download_root(tmp_path, identity) == roots[index]
        own = roots[index] / f"private-{index}.txt"
        other = roots[1 - index] / f"private-{1 - index}.txt"
        assert collect_workspace_download_references_from_payloads(
            [{"artifact_path": str(own)}, {"artifact_path": str(other)}],
            workspace_path=tmp_path,
            user_id=identity,
        ) == [{"path": own.name}]
        assert workspace_download_reference_for_path(
            other.name, workspace_path=tmp_path, user_id=identity
        ) is None


@pytest.mark.parametrize(
    "user_id",
    [
        "", " \t", "anonymous", "../alice", "alice/bob", "alice\\bob",
        "alice\x00", ".", "..", "alice.", "...",
    ],
)
def test_invalid_identity_never_falls_back_to_default(tmp_path: Path, user_id: str) -> None:
    secret = ensure_user_work_dir(tmp_path, "default") / "secret.txt"
    secret.write_bytes(b"default secret")

    with pytest.raises(WorkspaceDownloadError) as error:
        workspace_download_root(tmp_path, user_id)
    assert error.value.reason == "forbidden"
    with pytest.raises(WorkspaceDownloadError) as error:
        resolve_workspace_download_file(
            workspace_path=tmp_path, user_id=user_id, requested_path=secret.name
        )
    assert error.value.reason == "forbidden"
    for candidate in (str(secret), secret.name):
        assert workspace_download_reference_for_path(
            candidate, workspace_path=tmp_path, user_id=user_id
        ) is None
        assert collect_workspace_download_references_from_payloads(
            [{"artifact_path": candidate}], workspace_path=tmp_path, user_id=user_id
        ) == []


def test_collects_artifact_from_absolute_artifact_path(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    artifact_path = root / "exported-file.bin"
    artifact_path.write_bytes(b"artifact")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "artifact_export",
                "content": json.dumps({"success": True, "artifact_path": str(artifact_path)}),
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == [{"path": "exported-file.bin"}]


def test_collects_artifact_from_relative_download_path(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    artifact_path = root / "exported-file.bin"
    artifact_path.write_bytes(b"artifact")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "artifact_export",
                "content": {"success": True, "download_path": artifact_path.name},
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == [{"path": "exported-file.bin"}]


def test_ignores_hidden_runtime_download_paths(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    internal_file = root / ".atlasclaw" / "skills" / "skill-xlsx" / "cache" / "debug.txt"
    internal_file.parent.mkdir(parents=True)
    internal_file.write_text("internal", encoding="utf-8")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "skill_exec",
                "content": {
                    "is_error": False,
                    "details": {"download_path": ".atlasclaw/skills/skill-xlsx/cache/debug.txt"},
                },
            }
        ],
        start_index=0,
        target_tool_names=["skill_exec"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_absolute_hidden_runtime_download_paths(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    internal_file = root / ".atlasclaw" / "skills" / "skill-xlsx" / "cache" / "debug.txt"
    internal_file.parent.mkdir(parents=True)
    internal_file.write_text("internal", encoding="utf-8")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "skill_exec",
                "content": {
                    "is_error": False,
                    "details": {"download_path": str(internal_file)},
                },
            }
        ],
        start_index=0,
        target_tool_names=["skill_exec"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_read_tool_file_path_metadata(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    (root / "notes.txt").write_text("existing", encoding="utf-8")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "read",
                "content": {
                    "content": "existing",
                    "details": {"file_path": "notes.txt"},
                    "is_error": False,
                },
            }
        ],
        start_index=0,
        target_tool_names=["read"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_user_exports_outside_work_dir_as_direct_download_area(tmp_path: Path) -> None:
    exports = _user_area(tmp_path, "alice", "exports")
    artifact_path = exports / "exported.pptx"
    artifact_path.write_bytes(b"artifact")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "pptx_create_deck",
                "content": {"success": True, "artifact_path": str(artifact_path)},
            }
        ],
        start_index=0,
        target_tool_names=["pptx_create_deck"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_failed_write_file_path_metadata(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    (root / "stale.txt").write_text("old", encoding="utf-8")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "write",
                "content": {
                    "details": {"file_path": "stale.txt"},
                    "is_error": True,
                },
            }
        ],
        start_index=0,
        target_tool_names=["write"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_collects_embedded_tool_results_once(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "alice", "work_dir")
    report = root / "report.bin"
    report.write_bytes(b"artifact")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "artifact_export",
                        "content": {"artifact_path": str(report)},
                    },
                    {
                        "tool_name": "artifact_export",
                        "content": {"artifact_path": str(report)},
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == [{"path": "report.bin"}]


def test_collects_object_actions_from_matching_tool_results() -> None:
    refs = collect_object_action_references_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "list_approvals",
                        "content": {
                            "object_actions": [
                                {
                                    "index": 1,
                                    "object_type": "approval_request",
                                    "object_id": "REQ-001",
                                    "object_name": "Approval request",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/requests/REQ-001",
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                    {
                        "tool_name": "other_tool",
                        "content": {
                            "object_actions": [
                                {
                                    "object_id": "ignored",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/requests/ignored",
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["list_approvals"],
    )

    assert refs == [
        {
            "object_actions": [
                {
                    "action_id": "open_detail",
                    "kind": "open_url",
                    "href": "https://console.example.com/requests/REQ-001",
                }
            ],
            "index": 1,
            "object_type": "approval_request",
            "object_id": "REQ-001",
            "object_name": "Approval request",
        }
    ]


def test_latest_matching_tool_result_without_object_actions_clears_actions() -> None:
    refs = collect_object_action_references_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "list_approvals",
                        "content": {
                            "object_actions": [
                                {
                                    "index": 1,
                                    "object_id": "REQ-001",
                                    "object_name": "Approval request",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/requests/REQ-001",
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                    {
                        "tool_name": "list_approvals",
                        "content": {
                            "url": "https://console.example.com/requests/ignored",
                        },
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["list_approvals"],
    )

    assert refs == []


def test_empty_latest_object_actions_publishes_clear_update_only_after_prior_actions() -> None:
    refs, should_publish = collect_object_action_reference_update_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "list_approvals",
                        "content": {
                            "object_actions": [
                                {
                                    "index": 1,
                                    "object_id": "REQ-001",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/requests/REQ-001",
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                    {
                        "tool_name": "list_approvals",
                        "content": {"message": "detail has no current actions"},
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["list_approvals"],
    )

    assert refs == []
    assert should_publish is True


def test_provider_without_object_actions_does_not_publish_empty_protocol_update() -> None:
    refs, should_publish = collect_object_action_reference_update_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "list_approvals",
                        "content": {"message": "ordinary provider result"},
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["list_approvals"],
    )

    assert refs == []
    assert should_publish is False


def test_collects_latest_object_actions_when_lookup_precedes_detail() -> None:
    refs = collect_object_action_references_from_tool_results(
        messages=[
            {
                "role": "assistant",
                "tool_results": [
                    {
                        "tool_name": "list_resources",
                        "content": {
                            "object_actions": [
                                {
                                    "index": 1,
                                    "object_id": "vm-1",
                                    "object_name": "vm-1",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/resources/vm-1",
                                        }
                                    ],
                                },
                                {
                                    "index": 2,
                                    "object_id": "vm-2",
                                    "object_name": "vm-2",
                                    "object_actions": [
                                        {
                                            "action_id": "open_detail",
                                            "kind": "open_url",
                                            "href": "https://console.example.com/resources/vm-2",
                                        }
                                    ],
                                },
                            ]
                        },
                    },
                    {
                        "tool_name": "resource_detail",
                        "content": {
                            "object_id": "vm-1",
                            "object_name": "vm-1",
                            "object_actions": [
                                {
                                    "action_id": "open_detail",
                                    "kind": "open_url",
                                    "href": "https://console.example.com/resources/vm-1",
                                }
                            ],
                        },
                    },
                ],
            }
        ],
        start_index=0,
        target_tool_names=["list_resources", "resource_detail"],
    )

    assert refs == [
        {
            "object_actions": [
                {
                    "action_id": "open_detail",
                    "kind": "open_url",
                    "href": "https://console.example.com/resources/vm-1",
                }
            ],
            "object_id": "vm-1",
            "object_name": "vm-1",
        }
    ]


def test_ignores_other_user_artifact_path(tmp_path: Path) -> None:
    root = _user_area(tmp_path, "bob", "work_dir")
    artifact_path = root / "empty.bin"
    artifact_path.write_bytes(b"artifact")

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "artifact_export",
                "content": {"artifact_path": str(artifact_path)},
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_symlink_escape_artifact_path(tmp_path: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlink is not available on this platform")

    root = _user_area(tmp_path, "alice", "work_dir")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    linked = root / "linked.bin"
    linked.symlink_to(outside)

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "artifact_export",
                "content": {"artifact_path": str(linked)},
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []


def test_ignores_symlinked_workspace_work_dir_root(tmp_path: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlink is not available on this platform")

    outside_users = tmp_path / "outside-users"
    root = outside_users / "alice" / "work_dir"
    root.mkdir(parents=True)
    artifact_path = root / "outside-root.bin"
    artifact_path.write_bytes(b"artifact")
    (tmp_path / "users").symlink_to(outside_users, target_is_directory=True)

    refs = collect_workspace_download_references_from_tool_results(
        messages=[
            {
                "role": "tool",
                "tool_name": "artifact_export",
                "content": {"artifact_path": str(artifact_path)},
            }
        ],
        start_index=0,
        target_tool_names=["artifact_export"],
        workspace_path=tmp_path,
        user_id="alice",
    )

    assert refs == []
