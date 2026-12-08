<?php
/**
 * Bonovela mail relay — runs on the Truehost (cPanel) hosting for bonovela.com.
 *
 * Render's free plan blocks SMTP, so Django POSTs each email here over HTTPS
 * and this script hands it to the hosting's own mail server.
 *
 * Install: upload this folder to public_html/mail-relay/ and fill in config.php:
 * the secret (the same value as MAIL_RELAY_KEY on Render) and the mailbox
 * password it sends with.
 *
 * Request: POST JSON {key, to, subject, text, html?, from_name?, reply_to?}
 *          (the key may come in the X-Relay-Key header instead)
 * Reply:   {"ok": true} or {"ok": false, "error": "..."} with a 4xx/5xx status.
 */

header('Content-Type: application/json');
ini_set('display_errors', '0');

function reply($status, $data) {
    http_response_code($status);
    echo json_encode($data);
    exit;
}

// A PHP error (e.g. a function the host disabled) still answers in JSON.
register_shutdown_function(function () {
    $e = error_get_last();
    if ($e && in_array($e['type'], [E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR], true)) {
        reply(500, ['ok' => false, 'error' => 'PHP: ' . $e['message']]);
    }
});

/**
 * Send through the hosting's mail server with the mailbox's login (like a
 * mail app). Port 465 is SSL; 587 upgrades with STARTTLS.
 */
function smtp_send($cfg, $from, $recipients, $message) {
    $host = $cfg['smtp_host'] ?? 'localhost';
    $port = (int) ($cfg['smtp_port'] ?? 465);
    // localhost's certificate names the server, not "localhost": nothing to intercept there.
    $local = in_array($host, ['localhost', '127.0.0.1'], true);
    $ctx = stream_context_create(['ssl' => ['verify_peer' => !$local, 'verify_peer_name' => !$local,
                                            'allow_self_signed' => $local]]);
    $fp = @stream_socket_client(($port === 465 ? 'ssl://' : 'tcp://') . "$host:$port", $errno, $errstr, 20,
                                STREAM_CLIENT_CONNECT, $ctx);
    if (!$fp) {
        throw new Exception("Cannot reach the mail server $host:$port ($errstr)");
    }
    stream_set_timeout($fp, 20);
    // $label names the step in errors, so the login is never echoed back.
    $cmd = function ($line, $expect, $label = null) use ($fp) {
        if ($line !== null) {
            fwrite($fp, $line . "\r\n");
        }
        $reply = '';
        while (($row = fgets($fp, 515)) !== false) {
            $reply .= $row;
            if (strlen($row) < 4 || $row[3] === ' ') {
                break;
            }
        }
        if (!in_array((int) substr($reply, 0, 3), (array) $expect, true)) {
            $what = $label ?? ($line === null ? 'greeting' : explode(' ', $line)[0]);
            throw new Exception("Mail server refused $what: " . trim($reply));
        }
        return $reply;
    };
    $cmd(null, 220);
    $cmd('EHLO bonovela.com', 250);
    if ($port === 587) {
        $cmd('STARTTLS', 220);
        stream_context_set_option($fp, 'ssl', 'peer_name', $host);
        if (!stream_socket_enable_crypto($fp, true, STREAM_CRYPTO_METHOD_TLS_CLIENT)) {
            throw new Exception('STARTTLS failed');
        }
        $cmd('EHLO bonovela.com', 250);
    }
    $cmd('AUTH LOGIN', 334);
    $cmd(base64_encode($cfg['smtp_user'] ?? $from), 334, 'the username');
    $cmd(base64_encode($cfg['smtp_password']), 235, 'the login (check smtp_user / smtp_password)');
    $cmd("MAIL FROM:<$from>", 250);
    foreach ($recipients as $r) {
        $cmd("RCPT TO:<$r>", [250, 251]);
    }
    $cmd('DATA', 354);
    // Lines starting with "." are doubled so they don't end the message early.
    fwrite($fp, preg_replace('/^\./m', '..', $message) . "\r\n.\r\n");
    $cmd(null, 250, 'the message');
    fwrite($fp, "QUIT\r\n");
    fclose($fp);
}

$config = require __DIR__ . '/config.php';
if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    reply(405, ['ok' => false, 'error' => 'POST only']);
}
$secret = trim($config['secret'] ?? '');
if (strlen($secret) < 32) {
    reply(500, ['ok' => false, 'error' => 'Relay secret not set: put a 32+ character secret in config.php']);
}
$in = json_decode(file_get_contents('php://input'), true);
if (!is_array($in)) {
    reply(400, ['ok' => false, 'error' => 'Body must be JSON']);
}
// The key travels in the body too: some shared hosts drop custom headers.
$key = trim($in['key'] ?? ($_SERVER['HTTP_X_RELAY_KEY'] ?? ''));
if ($key === '') {
    reply(403, ['ok' => false, 'error' => 'No relay key received']);
}
if (!hash_equals($secret, $key)) {
    reply(403, ['ok' => false, 'error' => 'Relay key does not match config.php']);
}
$to = $in['to'] ?? [];
$to = is_array($to) ? $to : [$to];
$subject = trim($in['subject'] ?? '');
$text = $in['text'] ?? '';
$html = $in['html'] ?? '';
if (!$to || count($to) > 5 || $subject === '' || ($text === '' && $html === '')) {
    reply(400, ['ok' => false, 'error' => 'Need 1-5 recipients, a subject and a body']);
}
foreach ($to as $address) {
    if (!filter_var($address, FILTER_VALIDATE_EMAIL)) {
        reply(400, ['ok' => false, 'error' => "Invalid recipient: $address"]);
    }
}

// Headers: no line breaks may come from the request (header injection).
$clean = function ($s) { return trim(str_replace(["\r", "\n"], ' ', (string) $s)); };
$mime = function ($s) { return '=?UTF-8?B?' . base64_encode($s) . '?='; };

// The sender address is fixed here, so the relay can't be used to spoof others.
$fromName = $clean($in['from_name'] ?? '') ?: $config['from_name'];
$headers = [
    'From: ' . $mime($fromName) . ' <' . $config['from_email'] . '>',
    'MIME-Version: 1.0',
    'X-Mailer: Bonovela relay',
];
$replyTo = $clean($in['reply_to'] ?? '');
if ($replyTo && filter_var($replyTo, FILTER_VALIDATE_EMAIL)) {
    $headers[] = "Reply-To: $replyTo";
}

$part = function ($type, $body) {
    return "Content-Type: $type; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        . chunk_split(base64_encode($body));
};
if ($html !== '') {
    $boundary = 'bv_' . bin2hex(random_bytes(12));
    $headers[] = "Content-Type: multipart/alternative; boundary=\"$boundary\"";
    $body = "--$boundary\r\n" . $part('text/plain', $text ?: strip_tags($html))
        . "--$boundary\r\n" . $part('text/html', $html) . "--$boundary--\r\n";
} else {
    $headers[] = 'Content-Type: text/plain; charset=UTF-8';
    $headers[] = 'Content-Transfer-Encoding: base64';
    $body = chunk_split(base64_encode($text));
}

$subjectHeader = $mime($clean($subject));
try {
    if (!empty($config['smtp_password'])) {
        $domain = substr(strrchr($config['from_email'], '@'), 1);
        $message = implode("\r\n", array_merge([
            'To: ' . implode(', ', $to),
            "Subject: $subjectHeader",
            'Date: ' . date('r'),
            'Message-ID: <' . bin2hex(random_bytes(16)) . "@$domain>",
        ], $headers)) . "\r\n\r\n" . $body;
        smtp_send($config, $config['from_email'], $to, $message);
    } elseif (function_exists('mail') && mail(implode(', ', $to), $subjectHeader, $body, implode("\r\n", $headers),
                                              '-f' . $config['from_email'])) {
        // sent by the host's sendmail
    } else {
        reply(502, ['ok' => false, 'error' => 'PHP mail() is unavailable here: set smtp_password in config.php']);
    }
} catch (Throwable $e) {
    reply(502, ['ok' => false, 'error' => $e->getMessage()]);
}
reply(200, ['ok' => true]);
