# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Regression tests: a Gitea push must carry the files it touched.

The scheduler reconfigures a tenant after a push only when the Branch change
reports ``updatesConfig``. The Gitea driver built every Branch change with
``files = []``, so a merged ``zuul.yaml`` change never reconfigured the tenant
(docs/doc-exports PR 2147, 2026-12-18).
"""

import types
import unittest

from zuul.driver.gitea.giteaconnection import (
    GiteaConnection,
    GiteaEventConnector,
)
from zuul.driver.gitea.giteamodel import GiteaTriggerEvent
from zuul.driver.gitea.giteasource import GiteaSource
from zuul.model import ChangeKey

OLD = "1" * 40
NEW = "2" * 40
PROJECT = "docs/doc-exports"
CANONICAL = "gitea.example.com/docs/doc-exports"


def commit(added=(), modified=(), removed=()):
    return {
        "id": NEW,
        "added": list(added),
        "modified": list(modified),
        "removed": list(removed),
    }


def payload(commits, total=None):
    body = {
        "ref": "refs/heads/main",
        "before": OLD,
        "after": NEW,
        "repository": {"full_name": PROJECT},
        "commits": commits,
    }
    if total is not None:
        body["total_commits"] = total
    return body


class FakeCache:
    def __init__(self):
        self.updates = []

    def get(self, key):
        return None

    def set(self, key, change):
        pass

    def updateChangeWithRetry(self, key, change, update):
        update(change)
        self.updates.append((key, change))
        return change


def make_log():
    return types.SimpleNamespace(
        debug=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )


def make_connection():
    conn = GiteaConnection.__new__(GiteaConnection)
    conn.log = make_log()
    conn.connection_name = "gitea-vm"
    conn.canonical_hostname = "gitea.example.com"
    conn._change_cache = FakeCache()
    conn.getGitwebUrl = lambda *a, **k: "https://gitea.example.com/x"
    conn.clearConnectionCacheOnBranchEvent = (
        lambda event: setattr(event, "branch_updated", True))
    project = types.SimpleNamespace(name=PROJECT, canonical_name=CANONICAL)
    conn.source = types.SimpleNamespace(getProject=lambda name: project)
    return conn, project


def make_event(conn, body):
    connector = GiteaEventConnector.__new__(GiteaEventConnector)
    connector.connection = conn
    return connector._handlePushEvent(body)


def make_tenant():
    tpc = types.SimpleNamespace(
        isAlwaysDynamicBranch=lambda branch: False,
        extra_config_files=(),
        extra_config_dirs=(),
    )
    return types.SimpleNamespace(project_configs={CANONICAL: tpc})


def branch_change_from_source(body):
    """The change the scheduler gets for a push (GiteaSource.getChange)."""
    conn, project = make_connection()
    event = make_event(conn, body)
    source = GiteaSource.__new__(GiteaSource)
    source.log = make_log()
    source.connection = conn
    source.getProject = lambda name: project
    key = ChangeKey("gitea-vm", PROJECT, "Branch", "main", f"{OLD}..{NEW}")
    return event, source.getChange(key, event=event)


class TestGiteaPushFiles(unittest.TestCase):

    def test_zuul_yaml_push_updates_config(self):
        event, change = branch_change_from_source(
            payload([commit(modified=["zuul.yaml"])], total=1))
        self.assertTrue(event.branch_updated)
        self.assertEqual(change.files, ["zuul.yaml"])
        self.assertTrue(change.updatesConfig(make_tenant()))

    def test_docs_only_push_does_not_update_config(self):
        _, change = branch_change_from_source(payload([
            commit(added=["docs/secmaster/umn/a.html"]),
            commit(modified=["metadata.yaml"], removed=["docs/old.html"]),
        ], total=2))
        self.assertEqual(sorted(change.files), [
            "docs/old.html", "docs/secmaster/umn/a.html", "metadata.yaml"])
        self.assertFalse(change.updatesConfig(make_tenant()))

    def test_truncated_commit_list_is_unknown(self):
        commits = [commit(modified=["docs/a.html"])] * 5
        event, change = branch_change_from_source(payload(commits, total=7))
        self.assertIsNone(event.commits)
        self.assertIsNone(change.files)
        self.assertTrue(change.updatesConfig(make_tenant()))

    def test_commit_without_file_lists_is_unknown(self):
        _, change = branch_change_from_source(payload([{"id": NEW}]))
        self.assertIsNone(change.files)
        self.assertTrue(change.updatesConfig(make_tenant()))

    def test_null_file_lists_count_as_empty(self):
        body = payload([{"id": NEW, "added": None, "removed": None,
                         "modified": ["zuul.yaml"]}], total=1)
        _, change = branch_change_from_source(body)
        self.assertEqual(change.files, ["zuul.yaml"])

    def test_push_without_commits_is_unknown(self):
        _, change = branch_change_from_source(payload([]))
        self.assertIsNone(change.files)

    def test_connection_branch_change_carries_files(self):
        conn, _ = make_connection()
        event = make_event(
            conn, payload([commit(added=["zuul.d/jobs.yaml"])], total=1))
        key = ChangeKey("gitea-vm", PROJECT, "Branch", "main",
                        f"{OLD}..{NEW}")
        change = conn._getBranch(key, event=event)
        self.assertEqual(change.files, ["zuul.d/jobs.yaml"])
        self.assertTrue(change.updatesConfig(make_tenant()))

    def test_tag_change_keeps_empty_files(self):
        conn, _ = make_connection()
        body = payload([])
        body["ref"] = "refs/tags/v1"
        event = make_event(conn, body)
        key = ChangeKey("gitea-vm", PROJECT, "Tag", "v1", f"{OLD}..{NEW}")
        change = conn._getTag(key, event=event)
        self.assertEqual(change.files, [])

    def test_unknown_commits_survive_event_serialization(self):
        conn, _ = make_connection()
        commits = [commit(modified=["docs/a.html"])] * 5
        event = make_event(conn, payload(commits, total=7))
        restored = GiteaTriggerEvent()
        restored.updateFromDict(event.toDict())
        self.assertIsNone(restored.commits)
        self.assertIsNone(conn.getPushedFileNames(restored))

    def test_set_change_attributes_persists_in_cache(self):
        conn, project = make_connection()
        event = make_event(conn, payload([]))
        source = GiteaSource.__new__(GiteaSource)
        source.log = make_log()
        source.connection = conn
        source.getProject = lambda name: project
        key = ChangeKey("gitea-vm", PROJECT, "Branch", "main",
                        f"{OLD}..{NEW}")
        change = source.getChange(key, event=event)
        self.assertIsNone(change.files)
        change.cache_stat = types.SimpleNamespace(key=key)
        source.setChangeAttributes(change, files=["zuul.yaml"])
        self.assertEqual(change.files, ["zuul.yaml"])
        self.assertEqual(conn._change_cache.updates, [(key, change)])

    def test_set_change_attributes_without_cache_entry(self):
        conn, project = make_connection()
        change = types.SimpleNamespace(cache_stat=None, files=None)
        conn.updateChangeAttributes(change, files=[])
        self.assertEqual(change.files, [])
        self.assertEqual(conn._change_cache.updates, [])


if __name__ == "__main__":
    unittest.main()
