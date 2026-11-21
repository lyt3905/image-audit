import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from copy import deepcopy
from mye_c_automation.executor.service import ExecutorService
from test_local_execution import ApplyTests

class ExecuteSemanticsTests(unittest.TestCase):
    def test_no_actual_change_never_saves(self):
        with tempfile.TemporaryDirectory() as root:
            writer,plan=ApplyTests().fixture(root)
            writer.translate=Mock()
            plan['desired']={'titleEn':writer.data['titleEn']}
            result=ExecutorService(Mock(),writer,root).execute(plan,{},False)
            self.assertEqual(result['site_save_calls'],0);self.assertEqual(writer.calls,0)
            writer.translate.assert_not_called()

    def test_explicit_site_translation_result_must_match_readback(self):
        from mye_c_automation.product_state import canonical_state_hash
        for readback, response_title, expected in (
            ('原中文标题', '新中文标题', 'TRANSLATION_PENDING'),
            ('原中文标题', '原中文标题', 'TRANSLATED'),
            ('其他中文标题', '新中文标题', 'TRANSLATION_PENDING'),
            ('新中文标题', '新中文标题', 'TRANSLATED'),
        ):
            with self.subTest(readback=readback, response_title=response_title), tempfile.TemporaryDirectory() as root:
                writer, plan = ApplyTests().fixture(root)
                writer.data['titleTranslationZh'] = '原中文标题'
                plan['precondition']['state_sha256'] = canonical_state_hash(writer.data)
                plan['post_actions'] = {'translate_title': True}

                def translate(pid, title):
                    writer.data['titleTranslationZh'] = readback
                    return {'success': True, 'data': {'titleTranslationZh': response_title}}

                writer.translate = Mock(side_effect=translate)
                result = ExecutorService(Mock(), writer, root).execute(plan, {}, False)
                self.assertEqual(result['translation_status'], expected)
                self.assertEqual(result['translation_response'], {'success': True, 'data': {'titleTranslationZh': response_title}})
                writer.translate.assert_called_once()
                self.assertEqual(writer.calls, 1)

    def test_changed_readback_cannot_supply_a_missing_api_translation(self):
        with tempfile.TemporaryDirectory() as root:
            writer, plan = ApplyTests().fixture(root)
            plan['post_actions'] = {'translate_title': True}
            response = {'success': True, 'data': {}, 'message': 'queued'}

            def translate(pid, title):
                writer.data['titleTranslationZh'] = 'Changed without a returned translation'
                return response

            writer.translate = Mock(side_effect=translate)
            result = ExecutorService(Mock(), writer, root).execute(plan, {}, False)
            self.assertEqual(result['translation_status'], 'TRANSLATION_PENDING')
            self.assertEqual(result['translation_response'], response)

    def test_unchanged_chinese_title_is_pending_after_translation(self):
        from mye_c_automation.product_state import canonical_state_hash
        with tempfile.TemporaryDirectory() as root:
            writer, plan = ApplyTests().fixture(root)
            writer.data['titleTranslationZh'] = 'Original Chinese'
            plan['precondition']['state_sha256'] = canonical_state_hash(writer.data)
            plan['post_actions'] = {'translate_title': True}
            writer.translate = Mock(return_value={'ok': True})
            result = ExecutorService(Mock(), writer, root).execute(plan, {}, False)
            self.assertEqual(result['translation_status'], 'TRANSLATION_PENDING')
            self.assertEqual(writer.calls, 1)
            writer.translate.assert_called_once()

    def test_translation_failure_is_pending_without_second_save(self):
        with tempfile.TemporaryDirectory() as root:
            writer,plan=ApplyTests().fixture(root)
            plan['desired']={'titleEn':'Updated title'};plan['post_actions']={'translate_title':True}
            writer.translate=Mock(side_effect=TimeoutError('translation timeout'))
            result=ExecutorService(Mock(),writer,root).execute(plan,{},False)
            self.assertEqual(writer.calls,1);writer.translate.assert_called_once()
            self.assertEqual(result['translation_status'],'TRANSLATION_PENDING')
            self.assertEqual(result['site_save_calls'],1)
