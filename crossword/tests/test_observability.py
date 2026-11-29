import json
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from langchain_core.messages import AIMessage

from crossword.observability import (
    GenerationLogFormatter, generation_context, log_event, timed_stage,
)
from crossword.services.crossword_service import CrosswordService
from crossword.services.llm_service import Clue, CrosswordClueGenerator, WordList


@override_settings(FALLBACK_MODEL="")
class GenerationLoggingTests(SimpleTestCase):
    def events(self, captured):
        formatter = GenerationLogFormatter()
        return [json.loads(formatter.format(record)) for record in captured.records]

    def generator(self, response):
        with patch('crossword.services.llm_service._get_llm') as factory:
            factory.return_value = Mock(model='test-model', timeout=10, max_retries=2)
            generator = CrosswordClueGenerator()
            factory.return_value.with_structured_output.assert_called_once_with(WordList, include_raw=True)
        generator.chain = Mock()
        generator.chain.invoke.return_value = response
        return generator

    def test_llm_start_precedes_call_and_success_has_usage_and_model(self):
        response = {
            'raw': AIMessage(
                content='do not log answers', id='provider-response-id',
                response_metadata={'model_name': 'provider-model', 'finish_reason': 'STOP'},
                usage_metadata={'input_tokens': 20, 'output_tokens': 12, 'total_tokens': 32,
                                'output_token_details': {'reasoning': 5}},
            ),
            'parsed': WordList(clues=[Clue(word='SEA LION', clue='A marine animal')]),
            'parsing_error': None,
        }
        generator = self.generator(response)
        with self.assertLogs('crossword.generation', level='INFO') as captured:
            def invoke(payload):
                self.assertEqual(captured.records[-1].getMessage(), 'llm.call.started')
                return response
            generator.chain.invoke.side_effect = invoke
            self.assertEqual(generator.generate('private category', 1), {'SEALION': 'A marine animal'})
        events = self.events(captured)
        start, end = events
        self.assertEqual(start['model'], 'test-model')
        self.assertEqual(start['requested_entries'], 1)
        self.assertEqual(start['max_retries'], 2)
        self.assertEqual(end['response_model'], 'provider-model')
        self.assertEqual(end['total_tokens'], 32)
        self.assertEqual(end['reasoning_tokens'], 5)
        self.assertEqual(end['unique_entries'], 1)
        self.assertGreaterEqual(end['duration_ms'], 0)
        self.assertEqual(start['generation_id'], end['generation_id'])
        self.assertTrue(start['generation_id'])
        for sensitive in ['private category', 'do not log answers', 'marine animal', 'SEA LION']:
            self.assertNotIn(sensitive, json.dumps(events))

    def test_llm_failure_and_parsing_failure_keep_cause_without_logging_payload(self):
        for parsing in [False, True]:
            with self.subTest(parsing=parsing):
                error = ValueError('private prompt or provider error payload')
                generator = self.generator({'raw': None, 'parsed': None, 'parsing_error': error})
                if not parsing:
                    generator.chain.invoke.side_effect = error
                with self.assertLogs('crossword.generation', level='INFO') as captured:
                    with self.assertRaises(RuntimeError) as raised:
                        generator.generate('private category', 2)
                self.assertIs(raised.exception.__cause__, error)
                failed = self.events(captured)[-1]
                self.assertEqual(failed['event'], 'llm.call.failed')
                self.assertEqual(failed['error_type'], 'ValueError')
                self.assertNotIn('private', json.dumps(self.events(captured)))

    def test_token_metadata_optional_and_duplicate_entries_warn(self):
        generator = self.generator({
            'raw': None,
            'parsed': WordList(clues=[Clue(word='CAT', clue='A pet'), Clue(word='CAT', clue='A feline')]),
            'parsing_error': None,
        })
        with self.assertLogs('crossword.generation', level='INFO') as captured:
            generator.generate('Animals', 2)
        events = self.events(captured)
        self.assertEqual(events[1]['event'], 'llm.entry_count_mismatch')
        self.assertIsNone(events[-1]['total_tokens'])
        self.assertEqual(events[-1]['unique_entries'], 1)

    def test_slow_stage_and_context_reset(self):
        with self.assertLogs('crossword.generation', level='INFO') as captured:
            with generation_context() as identifier:
                with patch('crossword.observability.perf_counter', side_effect=[0, 21]):
                    with timed_stage('llm.call', slow_after_ms=20000):
                        pass
                with generation_context() as nested:
                    self.assertEqual(identifier, nested)
            log_event('outside')
        events = self.events(captured)
        self.assertEqual(events[2]['event'], 'llm.call.slow')
        self.assertEqual(events[2]['duration_ms'], 21000)
        self.assertEqual(events[2]['level'], 'WARNING')
        self.assertIsNone(events[-1]['generation_id'])

    def test_provider_status_is_logged_without_error_message(self):
        class RateLimitError(Exception):
            code = 429

        with self.assertLogs('crossword.generation', level='INFO') as captured:
            with self.assertRaises(RateLimitError):
                with timed_stage('llm.call'):
                    raise RateLimitError('secret provider payload')
        failed = self.events(captured)[-1]
        self.assertEqual(failed['error_status_code'], 429)
        self.assertEqual(failed['error_type'], 'RateLimitError')
        self.assertNotIn('secret', json.dumps(failed))

    def test_concurrent_generations_do_not_share_context(self):
        def generate(_):
            with generation_context() as identifier:
                with generation_context() as nested:
                    self.assertEqual(identifier, nested)
                return identifier
        with ThreadPoolExecutor(max_workers=2) as executor:
            identifiers = list(executor.map(generate, range(4)))
        self.assertEqual(len(set(identifiers)), 4)

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_request_correlates_real_service_stages_and_response_header(self):
        service = CrosswordService(SimpleNamespace(generate=lambda category, count, mode='fast': {'CAT': 'A pet', 'CAR': 'A vehicle'}))
        with patch.dict('os.environ', {'USE_SAMPLE_CROSSWORD_DATA': 'false'}):
            with patch('crossword.views.crossword_service', service):
                with self.assertLogs('crossword.generation', level='INFO') as captured:
                    response = self.client.post('/crossword/', {'user_input': 'private topic', 'crossword-size': 'small'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        events = self.events(captured)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({event['generation_id'] for event in events}, {response['X-Crossword-Generation-ID']})
        for stage in ['request', 'generation', 'grid.build', 'grid.layouts', 'grid.repair', 'grid.finalize', 'response.render']:
            self.assertIn(stage + '.started', [event['event'] for event in events])
            self.assertIn(stage + '.completed', [event['event'] for event in events])
        self.assertEqual(events[-1]['outcome'], 'success')
        self.assertNotIn('private topic', json.dumps(events))

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_failed_request_keeps_correlation_and_reports_failure(self):
        with patch('crossword.views.crossword_service.generate', side_effect=RuntimeError('private failure')):
            with self.assertLogs('crossword.generation', level='INFO') as captured:
                response = self.client.post('/crossword/', {'user_input': 'private category'})
        events = self.events(captured)
        self.assertEqual(events[-1]['outcome'], 'error')
        self.assertEqual(events[-1]['generation_id'], response['X-Crossword-Generation-ID'])
        self.assertNotIn('private', json.dumps(events))

    def test_sample_mode_skips_llm_and_has_clear_source_event(self):
        generator = Mock()
        service = CrosswordService(generator)
        with patch.dict('os.environ', {'USE_SAMPLE_CROSSWORD_DATA': 'true'}):
            with patch.object(service, '_load_sample_data', return_value={'CAT': 'A pet'}):
                with self.assertLogs('crossword.generation', level='INFO') as captured:
                    service.generate('Animals', 'small')
        generator.generate.assert_not_called()
        events = self.events(captured)
        self.assertTrue(events[0]['sample_mode'])
        self.assertIn('clues.sample.completed', [event['event'] for event in events])
        self.assertNotIn('llm.call.started', [event['event'] for event in events])

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_wrapped_google_rate_limit_reaches_summary_and_friendly_429_response(self):
        from google.genai.errors import ClientError
        from langchain_google_genai.chat_models import GoogleRateLimitError

        payload = {'error': {
            'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'SECRET_API_KEY private prompt',
            'details': [
                {'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': [{
                    'quotaMetric': 'generativelanguage.googleapis.com/generate_content_free_tier_requests',
                    'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier',
                    'quotaDimensions': {'model': 'gemini-3.6-flash', 'project': 'PRIVATE_PROJECT'},
                    'quotaValue': '0', 'description': 'PRIVATE_DESCRIPTION',
                }]},
                {'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '30.2s'},
            ],
        }}
        provider_error = ClientError(429, payload)
        wrapper = GoogleRateLimitError('SECRET_API_KEY private provider payload')
        wrapper.__cause__ = provider_error
        generator = self.generator(None)
        generator.chain.invoke.side_effect = wrapper
        service = CrosswordService(generator)
        with patch.dict('os.environ', {'USE_SAMPLE_CROSSWORD_DATA': 'false'}):
            with patch('crossword.views.crossword_service', service):
                with self.assertLogs('crossword.generation', level='INFO') as captured:
                    response = self.client.post('/crossword/', {'user_input': 'private category'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        events = self.events(captured)
        failed = next(event for event in events if event['event'] == 'llm.call.failed')
        summary = events[-1]
        for event in [failed, summary]:
            self.assertEqual(event['error_status_code'], 429)
            self.assertEqual(event['root_error_type'], 'ClientError')
            self.assertIn('GoogleRateLimitError', event['error_chain'])
            self.assertEqual(event['error_code'], 'rate_limited')
            self.assertEqual(event['retry_after_seconds'], 31)
            self.assertEqual(event['quota_violations'][0]['limit'], 0)
            self.assertEqual(event['generation_id'], response['X-Crossword-Generation-ID'])
        self.assertEqual(summary['level'], 'ERROR')
        self.assertEqual(summary['status_code'], 429)
        self.assertContains(response, 'temporarily rate-limited', status_code=429)
        self.assertContains(response, '31 seconds', status_code=429)
        self.assertEqual(response['Retry-After'], '31')
        for secret in ['SECRET_API_KEY', 'private category', 'PRIVATE_PROJECT', 'PRIVATE_DESCRIPTION']:
            self.assertNotIn(secret, json.dumps(events))
            self.assertNotIn(secret, response.content.decode())

    def test_rate_limit_without_sdk_cause_is_still_identified(self):
        from langchain_google_genai.chat_models import GoogleRateLimitError
        from crossword.observability import error_diagnostics
        result = error_diagnostics(GoogleRateLimitError('private provider body'))
        self.assertEqual(result['error_code'], 'rate_limited')
        self.assertEqual(result['error_status_code'], 429)
        self.assertNotIn('retry_after_seconds', result)

    def test_malformed_provider_details_do_not_break_diagnostics(self):
        from crossword.observability import error_diagnostics
        for payload in [None, [], {'error': []}, {'error': {'details': None}},
                        {'details': [{'@type': 'QuotaFailure', 'violations': None}]},
                        {'details': [{'@type': 'RetryInfo', 'retryDelay': 'inf'}]}]:
            error = RuntimeError('private')
            error.details = payload
            self.assertEqual(error_diagnostics(error)['error_type'], 'RuntimeError')

    @override_settings(LLM_MAX_RETRIES=2)
    def test_llm_client_receives_explicit_retry_limit(self):
        from crossword.services.llm_service import _get_llm
        with patch('crossword.services.llm_service.init_chat_model') as factory:
            _get_llm()
        self.assertEqual(factory.call_args.kwargs['max_retries'], 2)
