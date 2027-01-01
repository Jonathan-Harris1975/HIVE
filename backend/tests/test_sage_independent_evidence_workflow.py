"""Exercise the exact inline code in the reusable workflow, not a duplicate."""
import copy
import datetime as dt
import pathlib
import unittest
import urllib.parse

WORKFLOW = pathlib.Path(__file__).resolve().parents[2] / '.github/workflows/verify-sage-repository-evidence.yml'
source = WORKFLOW.read_text().split("          python3 - <<'PYTHON'\n", 1)[1].split('          PYTHON\n', 1)[0]
namespace = {'__name__': 'test_sage_evidence'}
exec(compile('\n'.join(line[10:] for line in source.splitlines()), str(WORKFLOW), 'exec'), namespace)
verify = namespace['verify']
EvidenceError = namespace['EvidenceError']
WORKFLOWS = namespace['WORKFLOWS']
SHA = 'a' * 40
NOW = dt.datetime(2027, 1, 1, 5, tzinfo=dt.UTC)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.head = SHA
        self.repo = {'id': namespace['REPO_ID'], 'full_name': namespace['REPO'], 'private': True,
                     'default_branch': 'main', 'owner': {'id': namespace['OWNER_ID']}}
        self.runs = {}
        self.states = {}
        for i, (name, workflow_id) in enumerate(WORKFLOWS.items(), 1):
            self.states[workflow_id] = {'id': workflow_id, 'path': '.github/workflows/' + name, 'state': 'active'}
            self.runs[workflow_id] = [{'id': i, 'run_attempt': 1, 'event': 'push', 'head_branch': 'main',
                                      'head_sha': SHA, 'head_repository': {'id': self.repo['id']},
                                      'workflow_id': workflow_id, 'path': self.states[workflow_id]['path'],
                                      'status': 'completed', 'conclusion': 'success',
                                      'created_at': '2027-01-01T04:00:00Z', 'updated_at': '2027-01-01T04:10:00Z'}]

    def get(self, path):
        if path == '':
            return self.repo
        if path == '/branches/main':
            return {'commit': {'sha': self.head}}
        parts = path.split('/')
        key = int(parts[3])
        if len(parts) == 4:
            return self.states[key]
        self.assertIn('head_sha=' + SHA, path)
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)['page'][0])
        return {'total_count': len(self.runs[key]), 'workflow_runs': self.runs[key][(page - 1) * 100:page * 100]}

    def go(self):
        return verify(self.get, SHA, NOW)

    def test_exact_three_pass_no_deployment_assertion(self):
        result = self.go()
        self.assertEqual(result['ci_status'], 'passed')
        self.assertEqual(set(result['checks']), set(WORKFLOWS))
        self.assertEqual(result['deployment_status'], 'unverified')
        self.assertEqual(result['native_protected_auto_merge'], 'unverified')
        self.assertEqual(set(result), {'schema', 'repository_id', 'revision', 'observed_at', 'checks',
                                       'ci_status', 'deployment_status', 'native_protected_auto_merge'})

    def test_public_repo_rejected(self):
        self.repo['private'] = False
        with self.assertRaises(EvidenceError):
            self.go()

    def test_wrong_owner_rejected(self):
        self.repo['owner']['id'] = 1
        with self.assertRaises(EvidenceError):
            self.go()

    def test_changed_head_rejected(self):
        self.head = 'b' * 40
        with self.assertRaises(EvidenceError):
            self.go()

    def test_head_race_rejected(self):
        count = 0
        def changing(path):
            nonlocal count
            if path == '/branches/main':
                count += 1
                if count == 2:
                    self.head = 'b' * 40
            return self.get(path)
        with self.assertRaises(EvidenceError):
            verify(changing, SHA, NOW)

    def test_wrong_workflow_path_rejected(self):
        next(iter(self.states.values()))['path'] = '.github/workflows/other.yml'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_disabled_workflow_rejected(self):
        next(iter(self.states.values()))['state'] = 'disabled_manually'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_latest_failure_cannot_be_hidden_by_previous_success(self):
        rows = next(iter(self.runs.values()))
        latest = copy.deepcopy(rows[0])
        latest.update(id=99, created_at='2027-01-01T04:20:00Z', conclusion='failure')
        rows.append(latest)
        with self.assertRaises(EvidenceError):
            self.go()

    def test_running_check_rejected(self):
        next(iter(self.runs.values()))[0]['status'] = 'in_progress'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_stale_check_rejected(self):
        next(iter(self.runs.values()))[0]['updated_at'] = '2026-12-29T00:00:00Z'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_wrong_sha_rejected(self):
        next(iter(self.runs.values()))[0]['head_sha'] = 'b' * 40
        with self.assertRaises(EvidenceError):
            self.go()

    def test_fork_run_rejected(self):
        next(iter(self.runs.values()))[0]['head_repository'] = {'id': 999}
        with self.assertRaises(EvidenceError):
            self.go()

    def test_pull_request_run_rejected(self):
        next(iter(self.runs.values()))[0]['event'] = 'pull_request'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_missing_check_rejected(self):
        next(iter(self.runs.values())).clear()
        with self.assertRaises(EvidenceError):
            self.go()

    def test_complete_paginated_history_uses_latest_run(self):
        rows = next(iter(self.runs.values()))
        for i in range(2, 102):
            row = copy.deepcopy(rows[0])
            row['id'] = i + 1000
            rows.append(row)
        result = self.go()
        self.assertEqual(result['checks'][next(iter(WORKFLOWS))]['run_id'], 1101)
        rows[-1]['conclusion'] = 'failure'
        with self.assertRaises(EvidenceError):
            self.go()

    def test_duplicate_across_pages_rejected(self):
        rows = next(iter(self.runs.values()))
        for i in range(2, 101):
            row = copy.deepcopy(rows[0])
            row['id'] = i + 1000
            rows.append(row)
        rows.append(copy.deepcopy(rows[0]))
        with self.assertRaises(EvidenceError):
            self.go()

    def test_pagination_budget_fails_closed(self):
        def excessive(path):
            response = self.get(path)
            if 'workflow_runs' in response:
                response['total_count'] = 1001
            return response
        with self.assertRaises(EvidenceError):
            verify(excessive, SHA, NOW)

    def test_paginated_history_rejected(self):
        def partial(path):
            response = self.get(path)
            if 'workflow_runs' in response:
                response['total_count'] += 1
            return response
        with self.assertRaises(EvidenceError):
            verify(partial, SHA, NOW)


if __name__ == '__main__':
    unittest.main()
