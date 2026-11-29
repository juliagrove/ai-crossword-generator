import json
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from google.genai.errors import ClientError
from langchain_google_genai.chat_models import GoogleRateLimitError

from crossword.observability import GenerationLogFormatter, error_diagnostics
from crossword.services.crossword_service import CrosswordService
from crossword.services.llm_service import Clue, CrosswordClueGenerator, WordList, _get_llm


@override_settings(FALLBACK_MODEL='fallback-model')
class ModelFallbackTests(SimpleTestCase):
    def response(self):
        return {'raw': None, 'parsed': WordList(clues=[Clue(word='CAT', clue='A pet')]), 'parsing_error': None}

    def model(self, name, chain):
        model = Mock(model=name, timeout=None, max_retries=2)
        model.with_structured_output.return_value = chain
        return model

    def generator(self):
        with patch('crossword.services.llm_service._get_llm') as factory:
            factory.return_value = self.model('primary-model', Mock())
            generator = CrosswordClueGenerator()
        generator.chain = Mock()
        return generator

    def quota_error(self):
        error = GoogleRateLimitError('PRIVATE provider response')
        error.__cause__ = ClientError(429, {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED'}})
        return error

    def events(self, captured):
        formatter = GenerationLogFormatter()
        return [json.loads(formatter.format(record)) for record in captured.records]

    def test_primary_success_never_initializes_fallback(self):
        generator = self.generator()
        generator.chain.invoke.return_value = self.response()
        with patch('crossword.services.llm_service._get_llm') as factory:
            self.assertEqual(generator.generate('Pets', 1), {'CAT': 'A pet'})
        factory.assert_not_called()
        generator.chain.invoke.assert_called_once()

    def test_rate_limit_switches_models_and_preserves_input_schema_and_correlation(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = self.quota_error()
        responses = []
        def fallback_call(prompt, **kwargs):
            responses.append(prompt)
            return self.response()
        fallback = self.model('fallback-model', fallback_call)
        with patch('crossword.services.llm_service._get_llm', return_value=fallback) as factory:
            with self.assertLogs('crossword.generation', level='INFO') as captured:
                result = generator.generate('PRIVATE category', 1)
        self.assertEqual(result, {'CAT': 'A pet'})
        factory.assert_called_once_with('fallback-model')
        fallback.with_structured_output.assert_called_once_with(WordList, include_raw=True)
        self.assertIn('PRIVATE category', responses[0].to_string())
        self.assertIn('Number of entries: 1', responses[0].to_string())
        events = self.events(captured)
        starts = [event for event in events if event['event'] == 'llm.call.started']
        self.assertEqual([event['model'] for event in starts], ['primary-model', 'fallback-model'])
        self.assertEqual([event['model_role'] for event in starts], ['primary', 'fallback'])
        self.assertEqual(events[-1]['event'], 'llm.fallback.completed')
        self.assertEqual(len({event['generation_id'] for event in events}), 1)
        self.assertNotIn('PRIVATE', json.dumps(events))
        self.assertEqual(generator.call_fields['model'], 'primary-model')

    def test_non_rate_errors_do_not_trigger_fallback(self):
        for error in [ValueError('invalid output'), ClientError(401, {}), ClientError(403, {}), ClientError(500, {}), TimeoutError(), ValueError('text containing 429')]:
            with self.subTest(error=type(error).__name__):
                generator = self.generator()
                generator.chain.invoke.side_effect = error
                with patch('crossword.services.llm_service._get_llm') as factory:
                    with self.assertRaises(RuntimeError) as raised:
                        generator.generate('Pets', 1)
                factory.assert_not_called()
                self.assertIs(raised.exception.__cause__, error)

    def test_plain_http_429_also_triggers_fallback(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = ClientError(429, {})
        with patch('crossword.services.llm_service._get_llm', return_value=self.model('fallback-model', lambda prompt, **kwargs: self.response())):
            self.assertEqual(generator.generate('Pets', 1), {'CAT': 'A pet'})

    def test_parsing_failure_does_not_trigger_fallback(self):
        generator = self.generator()
        generator.chain.invoke.return_value = {'raw': None, 'parsed': None, 'parsing_error': ValueError('invalid schema')}
        with patch('crossword.services.llm_service._get_llm') as factory:
            with self.assertRaises(RuntimeError):
                generator.generate('Pets', 1)
        factory.assert_not_called()

    def test_empty_or_identical_fallback_does_not_repeat_the_same_model(self):
        for name in ['', 'primary-model', 'models/primary-model']:
            with self.subTest(name=name), override_settings(FALLBACK_MODEL=name):
                generator = self.generator()
                generator.chain.invoke.side_effect = self.quota_error()
                with patch('crossword.services.llm_service._get_llm') as factory:
                    with self.assertRaises(RuntimeError):
                        generator.generate('Pets', 1)
                factory.assert_not_called()
                generator.chain.invoke.assert_called_once()

    def test_both_models_rate_limited_stop_after_one_fallback(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = self.quota_error()
        calls = []
        error = self.quota_error()
        def fail(prompt, **kwargs):
            calls.append(prompt)
            raise error
        with patch('crossword.services.llm_service._get_llm', return_value=self.model('fallback-model', fail)) as factory:
            with self.assertRaises(RuntimeError) as raised:
                generator.generate('Pets', 1)
        self.assertIs(raised.exception.__cause__, error)
        self.assertEqual(len(calls), 1)
        factory.assert_called_once()

    def test_fallback_non_rate_failure_is_not_misclassified_as_primary_429(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = self.quota_error()
        final_error = ClientError(401, {'error': {'code': 401, 'status': 'UNAUTHENTICATED'}})
        def fail(prompt, **kwargs):
            raise final_error
        with patch('crossword.services.llm_service._get_llm', return_value=self.model('fallback-model', fail)):
            with self.assertRaises(RuntimeError) as raised:
                generator.generate('Pets', 1)
        diagnosis = error_diagnostics(raised.exception)
        self.assertEqual(diagnosis['error_status_code'], 401)
        self.assertNotIn('error_code', diagnosis)
        self.assertNotIn('GoogleRateLimitError', diagnosis['error_chain'])

    def test_fallback_initialization_failure_is_logged_and_preserves_cause(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = self.quota_error()
        error = ValueError('PRIVATE invalid model configuration')
        with patch('crossword.services.llm_service._get_llm', side_effect=error):
            with self.assertLogs('crossword.generation', level='INFO') as captured:
                with self.assertRaises(RuntimeError) as raised:
                    generator.generate('Pets', 1)
        self.assertIs(raised.exception.__cause__, error)
        self.assertEqual(self.events(captured)[-1]['event'], 'llm.fallback.failed')
        self.assertNotIn('PRIVATE', json.dumps(self.events(captured)))

    def test_each_new_generation_starts_with_primary(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = [self.quota_error(), self.response()]
        with patch('crossword.services.llm_service._get_llm', return_value=self.model('fallback-model', lambda prompt, **kwargs: self.response())) as factory:
            generator.generate('Pets', 1)
            generator.generate('Pets', 1)
        factory.assert_called_once()
        self.assertEqual(generator.chain.invoke.call_count, 2)

    def test_model_factory_uses_requested_model_and_existing_credentials(self):
        with patch('crossword.services.llm_service.init_chat_model') as factory:
            _get_llm('fallback-model')
        self.assertEqual(factory.call_args.kwargs['model'], 'fallback-model')
        self.assertIn('api_key', factory.call_args.kwargs)

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_rate_limited_primary_and_successful_fallback_return_a_puzzle(self):
        generator = self.generator()
        generator.chain.invoke.side_effect = self.quota_error()
        with patch.dict('os.environ', {'USE_SAMPLE_CROSSWORD_DATA': 'false'}):
            with patch('crossword.views.crossword_service', CrosswordService(generator)):
                with patch('crossword.services.llm_service._get_llm', return_value=self.model('fallback-model', lambda prompt, **kwargs: self.response())):
                    with self.assertLogs('crossword.generation', level='INFO') as captured:
                        response = self.client.post('/crossword/', {'user_input': 'Pets'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertContains(response, 'crossword-table')
        events = self.events(captured)
        self.assertEqual(events[-1]['outcome'], 'success')
        self.assertEqual({event['generation_id'] for event in events}, {response['X-Crossword-Generation-ID']})
