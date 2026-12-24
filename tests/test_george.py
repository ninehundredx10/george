import copy
import os
import unittest
from unittest.mock import patch
import george as g


class Memory:
    def __init__(self):
        self.data = {'ledger': {}, 'owner': '123', 'paused': False, 'next_wake': 0,
                     'inbox': ['hello'], 'history': [], 'notes': '', 'candidates': {}, 'offset': 0}
        self.saved = []
    def save(self):
        self.saved.append(copy.deepcopy(self.data))


class GeorgeTests(unittest.TestCase):
    def test_stale_session_limit_cannot_end_fresh_session(self):
        s = Memory()
        s.data['notes'] = 'Since this is the last available call, I am ending the session.'
        stale = {'action': 'rest', 'stop_reason': 'session_limit', 'notes': 'WRONG: overwrite',
                 'decision_summary': 'Last available call.', 'next_wake_hours': 24}
        chosen = {'action': 'rest', 'stop_reason': 'chosen_rest', 'notes': 'A deliberate choice.',
                  'decision_summary': 'I choose to rest despite available calls.', 'next_wake_hours': 4}
        contexts = []
        def model(store, context):
            contexts.append(copy.deepcopy(context))
            return stale if len(contexts) == 1 else chosen
        with patch.object(g, 'think', side_effect=model):
            g.awaken(s, True)
        self.assertEqual(len(contexts), 2)
        self.assertEqual(contexts[0]['runtime']['calls_available_after_this_response'], 6)
        self.assertFalse(contexts[0]['runtime']['is_last_available_call'])
        self.assertIn('NOT reached', contexts[1]['runtime']['correction'])
        self.assertNotEqual(contexts[1]['memory'], 'WRONG: overwrite')
        self.assertFalse(s.data['last_session']['steps'][0]['accepted'])
        self.assertEqual(s.data['last_session']['end_reason'], 'chosen_rest')

    def test_previous_sessions_archived_and_live_counter_resets(self):
        s = Memory()
        choice = {'action': 'rest', 'stop_reason': 'chosen_rest', 'next_wake_hours': 4}
        with patch.object(g, 'think', return_value=choice) as model:
            g.awaken(s, True)
            old_id = s.data['last_session']['id']
            g.awaken(s, True)
        context = model.call_args[0][1]
        self.assertTrue(context['runtime']['new_session'])
        self.assertEqual(context['runtime']['calls_available_after_this_response'], 6)
        self.assertNotEqual(old_id, context['runtime']['session_id'])
        self.assertEqual(s.data['session_archive'][-1]['id'], old_id)

    def test_affordability_limits_live_allowance(self):
        s = Memory()
        s.data['ledger'][g.month()] = g.cap_cents() - 5
        with patch.object(g, 'think', return_value={'action': 'rest', 'stop_reason': 'session_limit',
                'next_wake_hours': 1}) as model:
            g.awaken(s, True)
        self.assertTrue(model.call_args[0][1]['runtime']['is_last_available_call'])
        self.assertEqual(s.data['last_session']['end_reason'], 'session_limit')

    def test_live_facts_are_in_instructions_and_strict_schema_requested(self):
        s = Memory()
        choice = {'action': 'rest', 'stop_reason': 'chosen_rest', 'url': '', 'notes': 'A question.',
                  'decision_summary': 'Rest by choice.', 'message': '', 'approval_request': '', 'next_wake_hours': 2}
        response = {'status': 'completed', 'output': [{'content': [{'type': 'output_text',
                    'text': g.json.dumps(choice)}]}]}
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake'}), patch.object(g, 'api', return_value=response) as api:
            g.think(s, {'memory': 'last available call', 'runtime': {'is_last_available_call': False}})
        request = api.call_args[0][1]
        self.assertIn('"is_last_available_call": false', request['instructions'])
        self.assertTrue(request['text']['format']['strict'])

    def test_reflection_can_continue_but_stops_at_seven_calls(self):
        s = Memory()
        decision = {'action': 'think', 'notes': 'A question of my own.',
                    'decision_summary': 'Consider an unresolved question.', 'next_wake_hours': 3}
        with patch.object(g, 'think', return_value=decision) as think, patch.object(g, 'send'), patch.object(g, 'read_web') as read:
            g.awaken(s, True)
        self.assertEqual(think.call_count, 7)
        read.assert_not_called()
        self.assertEqual(len(s.saved[-1]['last_session']['steps']), 7)
        self.assertEqual(s.data['notes'], 'A question of my own.')

    def test_rest_remains_valid_after_one_call(self):
        s = Memory()
        with patch.object(g, 'think', return_value={'action': 'rest', 'notes': 'No current question.',
                'decision_summary': 'Nothing I want to pursue now.', 'next_wake_hours': 5}) as think:
            g.awaken(s, True)
        self.assertEqual(think.call_count, 1)
        self.assertEqual(s.data['last_session']['steps'][0]['action'], 'rest')

    def test_cap_exact_and_never_exceeded(self):
        s = Memory()
        for _ in range(g.cap_cents() // g.RESERVATION_CENTS):
            self.assertTrue(g.reserve(s))
        self.assertFalse(g.reserve(s))
        self.assertEqual(s.data['ledger'][g.month()], g.cap_cents())

    def test_failed_send_retains_durable_outbox(self):
        s = Memory()
        s.data['outbox'] = ['hello']
        s.save()
        with patch.object(g, 'send', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                g.drain_outbox(s)
        self.assertEqual(s.data['outbox'], ['hello'])
        with patch.object(g, 'send'):
            g.drain_outbox(s)
        self.assertEqual(s.saved[-1]['outbox'], [])

    def test_state_encrypted_authenticated_round_trip(self):
        with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'test-high-entropy-token',
                'GITHUB_REPOSITORY': 'example/george', 'GH_STATE_TOKEN': 'fake'}):
            from urllib.error import HTTPError
            with patch.dict(os.environ, {'ALLOW_INITIALIZE': 'true'}), patch.object(g, 'api',
                    side_effect=HTTPError('https://example.com', 404, 'missing', {}, None)):
                store = g.Store()
            plain = b'{"private":"message"}'
            encrypted = store.cipher.encrypt(plain)
            self.assertNotIn(b'message', encrypted)
            self.assertEqual(store.cipher.decrypt(encrypted), plain)
            from cryptography.fernet import InvalidToken
            with self.assertRaises(InvalidToken):
                store.cipher.decrypt(encrypted[:-3] + b'xxx')

    def test_checkpoint_failure_prevents_paid_call(self):
        s = Memory()
        with patch.object(s, 'save', side_effect=RuntimeError), patch.object(g, 'api') as api:
            with self.assertRaises(RuntimeError):
                g.think(s, {})
            api.assert_not_called()

    def test_api_failure_keeps_reservation(self):
        s = Memory()
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake'}), patch.object(g, 'api', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                g.think(s, {})
        self.assertEqual(s.saved[-1]['ledger'][g.month()], 5)

    def test_new_month_new_bucket(self):
        s = Memory()
        s.data['ledger']['2000-01'] = 500
        self.assertTrue(g.reserve(s))
        self.assertEqual(s.data['ledger']['2000-01'], 500)

    def test_private_network_and_mixed_dns_blocked(self):
        for addr in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '::1'):
            with patch.object(g.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', (addr, 443))]):
                with self.assertRaises(ValueError):
                    g.public_addresses('example.com')

    def test_unsafe_url_schemes_and_credentials(self):
        for url in ('file:///etc/passwd', 'http://example.com', 'https://user:pass@example.com', 'https://example.com:8080'):
            with self.assertRaises(ValueError):
                g.read_web(url)

    def test_unpaired_and_paused_never_call_model(self):
        for owner, paused in ((None, False), ('123', True)):
            s = Memory()
            s.data.update(owner=owner, paused=paused)
            with patch.object(g, 'think') as think:
                g.awaken(s, True)
                think.assert_not_called()

    def test_unknown_chat_cannot_control_owner(self):
        s = Memory()
        update = {'update_id': 1, 'message': {'chat': {'id': 456, 'type': 'private'}, 'text': '/pause'}}
        with patch.object(g, 'telegram', return_value=[update]):
            g.poll(s)
        self.assertFalse(s.data['paused'])
        self.assertEqual(s.data['inbox'], ['hello'])

    def test_human_message_gets_receipt_without_model_call(self):
        s = Memory()
        update = {'update_id': 1, 'message': {'chat': {'id': 123, 'type': 'private'}, 'text': 'Are you there?'}}
        with patch.object(g, 'telegram', return_value=[update]), patch.object(g, 'think') as think:
            g.poll(s)
        think.assert_not_called()
        self.assertIn('Are you there?', s.saved[-1]['inbox'])
        self.assertIn('Message received', s.saved[-1]['outbox'][0])

    def test_pairing_requires_code_from_authorized_dispatch(self):
        s = Memory()
        s.data.pop('owner')
        update = {'update_id': 1, 'message': {'chat': {'id': 456, 'type': 'private'}, 'text': '/start'}}
        with patch.object(g, 'telegram', return_value=[update]), patch.object(g, 'send') as send:
            g.poll(s)
            self.assertNotIn('owner', s.data)
            code = send.call_args[0][1].split()[-1]
            with self.assertRaises(RuntimeError):
                g.pair(s, 'wrong')
            g.pair(s, code)
        self.assertEqual(s.data['owner'], '456')

    def test_sleep_and_budget_notice_no_paid_requests(self):
        s = Memory()
        s.data['ledger'][g.month()] = g.cap_cents()
        with patch.object(g, 'send') as send, patch.object(g, 'api') as api:
            g.awaken(s, True)
            g.awaken(s, True)
            self.assertEqual(send.call_count, 1)
            api.assert_not_called()

    def test_model_cannot_raise_cap_or_execute(self):
        s = Memory()
        bad = {'status': 'completed', 'output': [{'content': [{'type': 'output_text', 'text': '{"action":"execute", "cap":9999}'}]}]}
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake'}), patch.object(g, 'api', return_value=bad):
            with self.assertRaises(ValueError):
                g.think(s, {})
        self.assertEqual(g.cap_cents('2026-11'), 1000)
        self.assertEqual(g.DEFAULT_CAP_CENTS, 800)

    def test_november_increase_preserves_spend_and_december_cap(self):
        s = Memory()
        s.data['ledger']['2026-11'] = 500
        with patch.object(g, 'month', return_value='2026-11'):
            self.assertTrue(g.reserve(s))
        self.assertEqual(s.data['ledger']['2026-11'], 505)
        s.data['ledger']['2026-11'] = 1000
        with patch.object(g, 'month', return_value='2026-11'):
            self.assertFalse(g.reserve(s))
        with patch.object(g, 'month', return_value='2026-12'):
            self.assertEqual(g.cap_cents(), 800)
            self.assertTrue(g.reserve(s))
        self.assertEqual(s.data['ledger']['2026-11'], 1000)
        self.assertEqual(s.data['ledger']['2026-12'], 5)
        self.assertEqual(g.cap_cents('2027-01'), 800)

    def test_higher_cap_gets_new_exhaustion_notice(self):
        s = Memory()
        s.data['budget_notice'] = '2026-11:500'
        s.data['ledger']['2026-11'] = 1000
        with patch.object(g, 'month', return_value='2026-11'), patch.object(g, 'send') as send:
            g.awaken(s, True)
        self.assertIn('$10.00', send.call_args[0][1])
        self.assertEqual(s.data['budget_notice'], '2026-11:1000')


    def test_checkpoint_retry_does_not_overwrite_other_memory(self):
        from urllib.error import HTTPError
        with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'test-token',
                'GITHUB_REPOSITORY': 'example/george', 'GH_STATE_TOKEN': 'fake'}):
            with patch.object(g, 'api', return_value={'sha': 'before', 'content':
                    g.base64.b64encode(g.Fernet(g.base64.urlsafe_b64encode(
                        g.hashlib.sha256(b'test-token').digest())).encrypt(b'{}')).decode()}):
                store = g.Store()
        with patch.object(g.urllib.request, 'urlopen', side_effect=HTTPError(
                'https://example.com', 409, 'conflict', {}, None)) as put, \
                patch.object(g, 'api', return_value={'sha': 'other'}), patch.object(g.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'refusing overwrite'):
                store.save()
        self.assertEqual(put.call_count, 1)

    def test_checkpoint_ambiguous_success_is_not_repeated(self):
        from urllib.error import HTTPError
        store = g.Store.__new__(g.Store)
        store.cipher = g.Fernet(g.Fernet.generate_key())
        store.data, store.sha, store.url, store.headers = {}, 'before', 'https://example.com/state', {}
        observed = {}
        def put(request, timeout):
            encrypted = g.base64.b64decode(g.json.loads(request.data)['content'])
            observed['sha'] = g.hashlib.sha1(b'blob ' + str(len(encrypted)).encode() + b'\0' + encrypted).hexdigest()
            raise HTTPError(store.url, 502, 'bad gateway', {}, None)
        with patch.object(g.urllib.request, 'urlopen', side_effect=put) as request, \
                patch.object(g, 'api', side_effect=lambda *a, **k: observed), patch.object(g.time, 'sleep'):
            store.save()
        self.assertEqual(request.call_count, 1)
        self.assertEqual(store.sha, observed['sha'])

    def test_malformed_model_decision_reserves_and_retries_once(self):
        s = Memory()
        valid = {'action': 'rest', 'stop_reason': 'chosen_rest', 'url': '', 'notes': 'Test',
                 'decision_summary': 'Rest.', 'message': '', 'approval_request': '', 'next_wake_hours': 2}
        invalid = {'status': 'completed', 'output': []}
        good = {'status': 'completed', 'output': [{'content': [{'type': 'output_text',
                    'text': g.json.dumps(valid)}]}]}
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake'}), patch.object(g, 'api', side_effect=[invalid, good]) as api:
            g.awaken(s, True)
        self.assertEqual(api.call_count, 2)
        self.assertEqual(s.data['ledger'][g.month()], 10)
        self.assertFalse(s.data['last_session']['steps'][0]['accepted'])
        self.assertTrue(s.data['last_session']['steps'][1]['accepted'])


    def test_safe_read_and_poll_retry_transient_failure(self):
        for url, data in (('https://api.github.com/repos/example/george/contents/state.enc', None),
                          ('https://api.telegram.org/botSECRET/getUpdates', {'offset': 5})):
            with patch.object(g, '_api_once', side_effect=[g.URLError('secret'), {'ok': True}]) as request, \
                    patch.object(g.time, 'sleep'), patch('builtins.print') as log:
                self.assertEqual(g.api(url, data), {'ok': True})
                self.assertEqual(request.call_count, 2)
                self.assertNotIn('SECRET', str(log.call_args_list))
                self.assertNotIn('secret', str(log.call_args_list))

    def test_paid_and_telegram_send_never_retry(self):
        for url in ('https://api.openai.com/v1/responses', 'https://api.telegram.org/botSECRET/sendMessage'):
            with patch.object(g, '_api_once', side_effect=g.URLError('uncertain')) as request, \
                    patch.object(g.time, 'sleep') as sleep:
                with self.assertRaises(g.URLError):
                    g.api(url, {})
                self.assertEqual(request.call_count, 1)
                sleep.assert_not_called()

    def test_safe_read_does_not_retry_permanent_http_error(self):
        error = g.HTTPError('https://api.github.com', 401, 'unauthorized', {}, None)
        with patch.object(g, '_api_once', side_effect=error) as request, patch.object(g.time, 'sleep'):
            with self.assertRaises(g.HTTPError):
                g.api('https://api.github.com/repos/example/george')
            self.assertEqual(request.call_count, 1)

    def test_safe_read_retry_is_bounded(self):
        with patch.object(g, '_api_once', side_effect=g.URLError('offline')) as request, patch.object(g.time, 'sleep'):
            with self.assertRaises(g.URLError):
                g.api('https://api.github.com/repos/example/george')
            self.assertEqual(request.call_count, 3)


if __name__ == '__main__':
    unittest.main()
