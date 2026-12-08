"""Email over HTTPS through the Bonovela mail relay (mail_relay/send.php on
the Truehost hosting), for hosts that block SMTP ports such as Render's free
plan. Set MAIL_RELAY_URL and MAIL_RELAY_KEY to use it."""

import json
import urllib.error
import urllib.request
from email.utils import parseaddr

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


class RelayBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        sent = 0
        for msg in email_messages:
            try:
                self._send(msg)
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent

    def _send(self, msg):
        # The relay fixes the sender address; only the display name travels.
        payload = {'to': list(msg.to) + list(msg.cc) + list(msg.bcc), 'subject': msg.subject, 'text': msg.body,
                   'from_name': parseaddr(msg.from_email)[0]}
        if msg.reply_to:
            payload['reply_to'] = parseaddr(msg.reply_to[0])[1]
        for content, mimetype in getattr(msg, 'alternatives', []):
            if mimetype == 'text/html':
                payload['html'] = content
        request = urllib.request.Request(settings.MAIL_RELAY_URL, data=json.dumps(payload).encode(), method='POST',
                                         headers={'X-Relay-Key': settings.MAIL_RELAY_KEY,
                                                  'Content-Type': 'application/json',
                                                  # Some shared-host firewalls reject Python's default agent.
                                                  'User-Agent': 'Bonovela/1.0'})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as e:  # the relay says what's wrong in the body
            raise RuntimeError(f'Mail relay {e.code}: {e.read().decode(errors="replace")[:300]}') from e
        if not result.get('ok'):
            raise RuntimeError(f'Mail relay: {result}')
