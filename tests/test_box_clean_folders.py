# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

"""Tests for the kept-file report and --force-delete in aea-box-clean-folders."""

from unittest import mock

import pytest

from aea_editor_scripts import box_clean_folders as B


def _file(fid, name, size):
    return {'id': fid, 'name': name, 'size': size, 'path': f"/{name}"}


KEPT = [
    _file('1', 'README.pdf', 100),
    _file('2', 'report.PDF', 300),
    _file('3', 'program.do', 50),
    _file('4', 'Makefile', 10),
]


@pytest.fixture
def cleanup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # log file lands here
    c = B.BoxCleanup(test_mode=False)
    c.client = mock.MagicMock()
    return c


def test_extensions_are_grouped_case_insensitively_largest_first():
    assert B.BoxCleanup._summarize_by_extension(KEPT) == [
        ('.pdf', 2, 400), ('.do', 1, 50), ('(none)', 1, 10),
    ]


def test_force_delete_declined_deletes_nothing(cleanup, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'n')
    assert cleanup._force_delete_kept_files(KEPT) == KEPT
    cleanup.client.file.assert_not_called()


def test_force_delete_confirmed_deletes_every_kept_file(cleanup, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'y')
    assert cleanup._force_delete_kept_files(KEPT) == []
    assert cleanup.stats['files_deleted'] == 4
    assert cleanup.stats['bytes_deleted'] == 460


def test_force_delete_in_test_mode_does_not_prompt_or_delete(cleanup, monkeypatch):
    cleanup.test_mode = True
    monkeypatch.setattr('builtins.input', mock.Mock(side_effect=AssertionError))
    cleanup._force_delete_kept_files(KEPT)
    cleanup.client.file.assert_not_called()


# --- upload link ------------------------------------------------------------

def _folder_description(cleanup, description):
    cleanup.client.folder.return_value.get.return_value.description = description


def test_recorded_upload_link_is_disabled(cleanup):
    _folder_description(cleanup, "Upload link (file request 42): https://cornell.app.box.com/f/ab")
    cleanup.disable_file_request('9', 'aearep-1')
    cleanup.client.file_request.assert_called_once_with('42')
    cleanup.client.file_request.return_value.update_info.assert_called_once_with(
        data={'status': 'inactive'})


def test_folder_without_recorded_upload_link_is_left_alone(cleanup):
    _folder_description(cleanup, "Upload link: https://cornell.app.box.com/f/ab")
    cleanup.disable_file_request('9', 'aearep-1')
    cleanup.client.file_request.assert_not_called()


def test_upload_link_is_not_disabled_in_test_mode(cleanup):
    cleanup.test_mode = True
    _folder_description(cleanup, "Upload link (file request 42): https://cornell.app.box.com/f/ab")
    cleanup.disable_file_request('9', 'aearep-1')
    cleanup.client.file_request.assert_not_called()


def test_deletion_notice_uses_the_request_subtask_of_the_original_case(cleanup, monkeypatch):
    request = mock.Mock(key="AEAREP-2")
    jira = mock.Mock()
    jira.search_issues.side_effect = lambda jql, maxResults=None: (
        [request] if 'parent = "AEAREP-1"' in jql else [])
    jira.fields.return_value = []
    monkeypatch.setattr(cleanup, '_connect_jira_for_notify', lambda: jira)
    monkeypatch.setattr(cleanup, '_send_deletion_email', lambda subject, body: True)
    monkeypatch.setattr(B, 'find_last_revision', lambda jira, key: "AEAREP-3")
    monkeypatch.setattr(B, 'revision_chain', lambda jira, key: ["AEAREP-1", "AEAREP-3"], raising=False)

    cleanup.notify_restricted_data_deletion("1", "aearep-1")

    assert [c.args[0] for c in jira.add_comment.call_args_list] == ["AEAREP-3", "AEAREP-2"]


# --- skipped folders ----------------------------------------------------------

@pytest.fixture
def summary_lines(cleanup, monkeypatch, caplog):
    """Run the cleanup over the given {case number: ready} and return the logged lines."""
    def run(cases):
        folders = [(f"id{n}", f"aearep-{n}", n) for n in cases]
        monkeypatch.setattr(cleanup, 'authenticate_box', lambda: None)
        monkeypatch.setattr(cleanup, 'find_case_folders', lambda case: folders)
        monkeypatch.setattr(cleanup, 'get_or_create_completed_folder', lambda: 'done')
        monkeypatch.setattr(cleanup, 'check_jira_purge_status', lambda n: (cases[n], ''))
        monkeypatch.setattr(B.shutil, 'which', lambda cmd: cmd)
        cleanup.client.folder.return_value.get_items.return_value = []
        _folder_description(cleanup, '')
        monkeypatch.setattr(cleanup.logger, 'propagate', True)
        cleanup.test_mode = True
        with caplog.at_level('INFO'):
            cleanup.run()
        return [r.getMessage() for r in caplog.records]
    return run


def test_summary_counts_skipped_folders(summary_lines):
    lines = summary_lines({'1': False, '2': True, '3': False})
    assert [l.split() for l in lines if l.startswith('Folders skipped')] == [
        ['Folders', 'skipped:', '2']]


def test_not_ready_folders_are_named_on_the_last_line(summary_lines):
    lines = summary_lines({'1': False, '2': True, '3': False})
    assert lines[-1] == "✗ Not ready for purge - skipped: aearep-1, aearep-3"


def test_no_skipped_line_when_every_folder_is_ready(summary_lines):
    assert not any('Not ready for purge' in l for l in summary_lines({'2': True}))
