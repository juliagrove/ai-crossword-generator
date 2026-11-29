from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from google.genai.errors import ClientError
from langchain_core.runnables import RunnableLambda

from crossword.services.crossword_service import CrosswordService
from crossword.services.llm_service import Clue, CrosswordClueGenerator, WordList


@override_settings(LLM_MODEL_NAME='fast-model', DEEP_LLM_MODEL_NAME='deep-model', FALLBACK_MODEL='fallback-model', ALLOWED_HOSTS=['testserver'])
class GenerationModeTests(SimpleTestCase):
    def setUp(self):
        self.calls = []
        self.failures = {}
        self.barrier = None
        self.factory = patch('crossword.services.llm_service._get_llm', side_effect=self.make_model).start()
        self.addCleanup(patch.stopall)
        self.generator = CrosswordClueGenerator()

    def make_model(self, name=None):
        name = name or 'fast-model'
        def invoke(prompt):
            self.calls.append((name, prompt.to_string()))
            if self.barrier is not None:
                self.barrier.wait(timeout=5)
            if name in self.failures:
                raise self.failures[name]
            return {'raw': None, 'parsed': WordList(clues=[Clue(word='CAT', clue='A pet')]), 'parsing_error': None}
        return SimpleNamespace(model=name, timeout=None, max_retries=2, with_structured_output=Mock(return_value=RunnableLambda(invoke)))

    def test_default_is_fast(self):
        self.assertEqual(self.generator.generate('Pets', 1), {'CAT': 'A pet'})
        self.assertEqual([name for name, _ in self.calls], ['fast-model'])
        self.factory.assert_called_once_with()

    def test_deep_uses_deep_env_model_with_same_prompt(self):
        self.generator.generate('Pets', 1, mode='deep')
        self.assertEqual([name for name, _ in self.calls], ['deep-model'])
        self.factory.assert_called_with('deep-model')
        self.assertIn('Category: Pets', self.calls[0][1])
        self.assertIn('Number of entries: 1', self.calls[0][1])

    def test_both_modes_use_the_same_fallback_model_on_rate_limit(self):
        self.failures = {'fast-model': ClientError(429, {}), 'deep-model': ClientError(429, {})}
        for mode in ['fast', 'deep']:
            with self.subTest(mode=mode):
                self.calls.clear()
                with self.assertLogs('crossword.generation', level='INFO') as captured:
                    self.generator.generate('Pets', 1, mode=mode)
                self.assertEqual([name for name, _ in self.calls], [mode + '-model', 'fallback-model'])
                self.assertEqual({record.event_data['generation_mode'] for record in captured.records}, {mode})
                self.assertEqual(len({record.event_data['generation_id'] for record in captured.records}), 1)

    def test_deep_does_not_mutate_fast_or_fallback_configuration(self):
        self.generator.generate('Pets', 1, mode='deep')
        self.generator.generate('Pets', 1)
        self.assertEqual([name for name, _ in self.calls], ['deep-model', 'fast-model'])
        self.assertEqual(self.generator.call_fields['model'], 'fast-model')
        self.assertEqual(self.generator.fallback_model, 'fallback-model')

    def test_concurrent_modes_do_not_change_each_others_primary(self):
        self.barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.generator.generate, mode, 1, mode=mode) for mode in ['fast', 'deep']]
            for future in futures:
                self.assertEqual(future.result(timeout=10), {'CAT': 'A pet'})
        self.assertEqual({(name, 'Category: fast' in prompt) for name, prompt in self.calls}, {('fast-model', True), ('deep-model', False)})

    def test_non_429_deep_error_does_not_call_fallback(self):
        self.failures['deep-model'] = ClientError(403, {})
        with self.assertRaises(RuntimeError):
            self.generator.generate('Pets', 1, mode='deep')
        self.assertEqual([name for name, _ in self.calls], ['deep-model'])

    def test_missing_deep_model_fails_clearly_without_calling_fast_as_deep(self):
        with override_settings(DEEP_LLM_MODEL_NAME=''):
            generator = CrosswordClueGenerator()
        with self.assertRaisesMessage(RuntimeError, 'DEEP_LLM_MODEL_NAME is not configured'):
            generator.generate('Pets', 1, mode='deep')
        self.assertEqual(self.calls, [])
        self.assertEqual(generator.generate('Pets', 1), {'CAT': 'A pet'})

    def test_invalid_mode_cannot_select_a_model(self):
        with self.assertRaises(ValueError):
            self.generator.generate('Pets', 1, mode='invented')
        self.assertEqual(self.calls, [])

    def test_post_forwards_size_and_mode_through_service_to_llm(self):
        with patch.dict('os.environ', {'USE_SAMPLE_CROSSWORD_DATA': 'false'}):
            with patch('crossword.views.crossword_service', CrosswordService(self.generator)):
                for mode in ['fast', 'deep']:
                    for size, count in [('small', 20), ('medium', 50), ('large', 80), ('XL', 100)]:
                        with self.subTest(mode=mode, size=size):
                            response = self.client.post('/crossword/', {'user_input': 'Pets', 'crossword-size': size, 'generation-mode': mode}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
                            self.assertContains(response, 'crossword-table')
                            self.assertEqual(self.calls[-1][0], mode + '-model')
                            self.assertIn(f'Number of entries: {count}', self.calls[-1][1])

    def test_missing_post_mode_defaults_to_fast(self):
        with patch('crossword.views.crossword_service.generate', return_value=([], [], [])) as generate:
            self.client.post('/crossword/', {'user_input': 'Pets'})
        generate.assert_called_once_with('Pets', size='small', mode='fast')

    def test_invalid_post_mode_returns_400_without_generation(self):
        with patch('crossword.views.crossword_service.generate') as generate:
            response = self.client.post('/crossword/', {'user_input': 'Pets', 'generation-mode': 'invented'})
        self.assertEqual(response.status_code, 400)
        generate.assert_not_called()

    def test_home_has_native_mode_toggle_with_fast_checked(self):
        response = self.client.get('/crossword/')
        self.assertContains(response, 'name="generation-mode" value="fast" checked')
        self.assertContains(response, 'name="generation-mode" value="deep"')
        self.assertContains(response, 'Deep thinking')
        self.assertContains(response, 'name="crossword-size"')
