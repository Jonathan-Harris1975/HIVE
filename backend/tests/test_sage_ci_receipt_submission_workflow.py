"""Run the exact inline submission code with only inert synthetic HTTP fixtures."""
import contextlib
import io
import json
import pathlib
import tempfile
import unittest
import urllib.error
import urllib.parse

WORKFLOW = pathlib.Path(__file__).resolve().parents[2] / '.github/workflows/verify-sage-repository-evidence.yml'
step = WORKFLOW.read_text().split('      - name: Submit bounded CI-only receipt via GitHub workload identity', 1)[1]
source = step.split("          python3 - <<'PYTHON'\n", 1)[1].split('          PYTHON\n', 1)[0]
namespace = {'__name__': 'test_sage_ci_receipt_submission'}
exec(compile('\n'.join(line[10:] for line in source.splitlines()), str(WORKFLOW), 'exec'), namespace)
submit = namespace['submit_receipt']
issuer_endpoint = namespace['issuer_endpoint']
SubmissionError = namespace['SubmissionError']
AUDIENCE = namespace['AUDIENCE']
RECEIPT_ENDPOINT = namespace['RECEIPT_ENDPOINT']
SHA = 'a' * 40
BOOTSTRAP = 'synthetic-bootstrap-not-a-real-token'
JWT = 'fixture.header.signature'
ACK = {'ok': True, 'revision': SHA, 'observed_at': '2027-01-01T11:00:00.000Z',
       'producer_run_id': '123', 'producer_run_attempt': 1}


class Response:
    def __init__(self, value, *, status=200, content_type='application/json'):
        self.raw = json.dumps(value).encode() if not isinstance(value, bytes) else value
        self.status = status
        self.headers = {'Content-Type': content_type}

    def read(self, maximum):
        return self.raw[:maximum]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class Opener:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class TestSubmission(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.file = pathlib.Path(self.directory.name) / 'sage-ci-evidence.json'
        self.file.write_bytes(b'{"fixture":true}')
        self.env = {'RUNNER_TEMP': self.directory.name,
                    'ACTIONS_ID_TOKEN_REQUEST_URL': 'https://actions.githubusercontent.com/token?api-version=2&x=%2B',
                    'ACTIONS_ID_TOKEN_REQUEST_TOKEN': BOOTSTRAP,
                    'GITHUB_SHA': SHA, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1'}

    def assert_failure(self, opener, error):
        with self.assertRaises(SubmissionError) as raised, contextlib.redirect_stdout(io.StringIO()) as output:
            submit(self.env, opener)
        self.assertEqual(str(raised.exception), 'SAGE CI receipt submission failed closed ' + error)
        for secret in (BOOTSTRAP, JWT, 'raw-private-response', 'raw-private-error'):
            self.assertNotIn(secret, str(raised.exception))
            self.assertNotIn(secret, output.getvalue())

    def test_exact_root_and_subdomain_preserve_params_and_set_one_audience(self):
        for host in ('actions.githubusercontent.com', 'pipelines.example.actions.githubusercontent.com'):
            target = issuer_endpoint(f'https://{host}/token?api-version=2&x=%2B&blank=')
            self.assertEqual(urllib.parse.urlsplit(target).hostname, host)
            self.assertEqual(urllib.parse.parse_qsl(urllib.parse.urlsplit(target).query, keep_blank_values=True),
                             [('api-version', '2'), ('x', '+'), ('blank', ''), ('audience', AUDIENCE)])

    def test_unverified_endpoint_and_duplicate_audience_are_rejected_before_http(self):
        for target in (
                'http://actions.githubusercontent.com/token',
                'https://actions.githubusercontent.com.evil.invalid/token',
                'https://evil.invalid/token',
                'https://user@actions.githubusercontent.com/token',
                'https://actions.githubusercontent.com:444/token',
                'https://actions.githubusercontent.com/token#fragment',
                'https://actions.githubusercontent.com/token?audience=bad',
                'https://actions.githubusercontent.com/token?%61udience=bad'):
            self.env['ACTIONS_ID_TOKEN_REQUEST_URL'] = target
            opener = Opener()
            self.assert_failure(opener, '[stage=issuer_endpoint]')
            self.assertEqual(opener.requests, [])

    def test_exact_root_flow_uses_bootstrap_and_job_token_in_separate_requests(self):
        opener = Opener(Response({'value': JWT}), Response(ACK))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            submit(self.env, opener)
        self.assertEqual(len(opener.requests), 2)
        identity, receipt = (r[0] for r in opener.requests)
        self.assertEqual(identity.get_header('Authorization'), 'Bearer ' + BOOTSTRAP)
        self.assertEqual(receipt.get_header('Authorization'), 'Bearer ' + JWT)
        self.assertEqual(receipt.full_url, RECEIPT_ENDPOINT)
        self.assertEqual(receipt.get_method(), 'POST')
        self.assertEqual(receipt.data, self.file.read_bytes())
        self.assertEqual(receipt.get_header('Content-type'), 'application/json')
        self.assertNotIn(JWT, out.getvalue())

    def test_http_errors_report_only_stage_and_numeric_code(self):
        def error(code):
            return urllib.error.HTTPError('https://example.invalid/raw-private-error', code,
                                          'raw-private-error', {}, io.BytesIO(b'raw-private-response'))
        opener = Opener(error(403))
        self.assert_failure(opener, '[stage=identity_http] [http=403]')
        self.assertEqual(len(opener.requests), 1)
        opener = Opener(Response({'value': JWT}), error(401))
        self.assert_failure(opener, '[stage=receipt_http] [http=401]')
        self.assertEqual(len(opener.requests), 2)
        opener = Opener(error(302))
        self.assert_failure(opener, '[stage=identity_http] [http=302]')

    def test_invalid_identity_response_never_submits(self):
        for result in (Response({'value': 'raw-private-response'}), Response(b'raw-private-response'),
                       Response({'value': JWT}, content_type='text/html'),
                       Response(b'x' * 16385)):
            opener = Opener(result)
            self.assert_failure(opener, '[stage=identity_response]')
            self.assertEqual(len(opener.requests), 1)

    def test_receipt_response_and_ack_failure_have_separate_diagnostics(self):
        self.assert_failure(Opener(Response({'value': JWT}), Response(b'raw-private-response')),
                            '[stage=receipt_response]')
        self.assert_failure(Opener(Response({'value': JWT}), Response({**ACK, 'producer_run_id': '999'})),
                            '[stage=receipt_ack]')
        self.assert_failure(Opener(Response({'value': JWT}), Response({**ACK, 'revision': 'b' * 40})),
                            '[stage=receipt_ack]')

    def test_missing_bootstrap_or_file_fail_without_http(self):
        self.env.pop('ACTIONS_ID_TOKEN_REQUEST_TOKEN')
        self.assert_failure(Opener(), '[stage=issuer_endpoint]')
        self.file.unlink()
        self.assert_failure(Opener(), '[stage=receipt_file]')
