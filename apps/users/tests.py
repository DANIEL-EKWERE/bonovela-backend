import json
from unittest import mock

from django.test import SimpleTestCase, override_settings


@override_settings(EMAIL_BACKEND='apps.users.mail_backends.RelayBackend', MAIL_RELAY_KEY='test-key',
                   MAIL_RELAY_URL='https://bonovela.com/mail-relay/send.php',
                   DEFAULT_FROM_EMAIL='Bonovela <noreply@bonovela.com>')
class RelayBackendTests(SimpleTestCase):
    def test_sends_html_email_over_https(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
            self.assertTrue(send('ada@example.com', 'Activate your Bonovela account', 'emails/verify.html',
                                 'plain text', {'name': 'Ada', 'button_url': 'https://x', 'button_label': 'GO'}))
        request = urlopen.call_args[0][0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://bonovela.com/mail-relay/send.php')
        self.assertEqual((request.get_header('X-relay-key'), body['key']), ('test-key', 'test-key'))
        self.assertEqual((body['to'], body['from_name'], body['text']), (['ada@example.com'], 'Bonovela', 'plain text'))
        self.assertIn('https://x', body['html'])

    def test_relay_refusal_counts_as_failure(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": false, "error": "refused"}'
            self.assertFalse(send('ada@example.com', 'Hi', 'emails/verify.html', 'text', {'name': 'Ada'}))

    def test_failure_is_reported_not_raised(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen', side_effect=OSError('blocked')):
            self.assertFalse(send('ada@example.com', 'Hi', 'emails/verify.html', 'text', {'name': 'Ada'}))
